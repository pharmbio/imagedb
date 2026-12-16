#!/usr/bin/env python3

import logging
import argparse
import os
import time
import traceback
from pathlib import Path
from typing import Dict, List

import json
from datetime import datetime

from concurrent.futures import ThreadPoolExecutor, as_completed

import filenames.filename_parser
from filenames.channel_map_db import ChannelMapUnavailable
import image_tools
import settings as imgdb_settings
import file_utils

from database import Database
from image import Image


def _touch_liveness():
    """
    Update liveness probe file with current epoch timestamp.
    Intended to be used by Kubernetes exec/file-based probes.
    """
    alive_path = getattr(imgdb_settings, "LIVENESS_FILE", None)
    if not alive_path:
        return

    try:
        alive_path_obj = Path(alive_path)
        alive_path_obj.parent.mkdir(parents=True, exist_ok=True)
        # Use integer seconds to make shell-based probes simpler
        with open(alive_path_obj, "w") as f:
            f.write(str(int(time.time())))
    except Exception:
        # Liveness update should never break main processing
        logging.exception("Failed to update liveness file")


def addImageToImagedb(img: Image):
    """
    Insert the image (and its plate acquisition) into the db and queue it for S3 upload.
    Precondition: the caller has checked file_utils.is_image_ready(), so only completely
    written images reach the images table and the upload_to_s3 queue. process_image() is
    the only caller. Thumbs are made separately by ensure_thumb().
    """

    # check if image exists if so exit, exiting before creating plate_acq means that you can delete plate_acq from db and just keep files
    if img.exists_in_db():
        logging.debug('image exists in db already, return')
        return

    # First select plate acquisition id, or insert it if not there
    plate_acq_id = Database.get_instance().select_or_insert_plate_acq(img)

    # Insert into images table
    img_id = Database.get_instance().insert_meta_into_table_images(img, plate_acq_id)

    # return if nothing was inserted
    if img_id is None:
        # conflict → someone else beat us to it; skip upload & thumb
        return

    # Insert into upload_to_s3 table (only reached for images that passed is_image_ready)
    if img.is_upload_to_s3():
        Database.get_instance().insert_into_upload_table(img, plate_acq_id, img_id)


def wants_thumb(img: Image) -> bool:
    """False for microscope thumbnails and images the parser says should not get a thumb."""
    return not img.is_thumbnail() and img.is_make_thumb()


def thumb_missing(img: Image) -> bool:
    """True if the image should have a thumb and its .png doesn't exist yet."""
    if not wants_thumb(img):
        return False
    thumb_path = img.make_thumb_path(imgdb_settings.IMAGES_THUMB_FOLDER)
    # makeThumb writes <name>.png, so check that (thumb_path still has the image extension)
    return not Path(thumb_path).with_suffix(".png").is_file()


def ensure_thumb(img: Image):
    """
    Make the thumb if the image should have one and its .png doesn't exist yet.

    process_image() calls it for new images and for images already in the db whose thumb
    is missing (e.g. a failed thumb write), so those get one the next time the image is
    processed (after the processed dict is cleared or a restart). Only unfinished/recent
    acquisitions are scanned, finished ones are skipped.
    One attempt only: images that are not completely written never get here, so a failure
    means a really broken file (the old 3 x 10 s retry blocked a worker for 30 s per image).
    """
    if not thumb_missing(img):
        return

    thumb_path = img.make_thumb_path(imgdb_settings.IMAGES_THUMB_FOLDER)

    logging.debug(f"make thumb: {thumb_path}")
    try:
        image_tools.makeThumb(img.get_path(), thumb_path, False)
    except FileNotFoundError:
        # image deleted after it was queued
        logging.warning("image deleted before thumb could be made, skipping: " + str(img.get_path()))
    except Exception as e:
        logging.error(f"Exception making thumb image (not retried): {e} image: {img.get_path()} thumb_path: {thumb_path}")


def process_image(img_path: str) -> bool:
    """Returns False if the image was skipped because it is not completely written yet."""
    # image can have been deleted after the dir was scanned (e.g. trash images removed by user)
    if not os.path.exists(img_path):
        logging.warning(f"image deleted after dir scan, skipping: {img_path}")
        return True

    # parse meta (from the path only, the image file itself is not read)
    img_meta = filenames.filename_parser.parse_path_and_file(img_path)
     # img meta should never be None
    if img_meta is None:
        raise Exception('img_meta is None')

    img = Image.from_meta(img_meta)

    # thumbnails written by the microscope are not imported (is_thumbnail, not wants_thumb:
    # images with make_thumb=False are still imported)
    if img.is_thumbnail():
        processed[img.get_path()] = time.time()
        return True

    # Cheap checks first: an image already in the db with its thumb needs nothing, so don't
    # open it. is_image_ready reads the file over NFS, and after a restart every image of
    # every unfinished acquisition comes through here again (~100k per large plate).
    in_db = img.exists_in_db()
    if in_db and not thumb_missing(img):
        processed[img.get_path()] = time.time()
        return True

    # image visible but not completely written yet (e.g. Nikon over SMB): skip it WITHOUT
    # marking it processed, so the next poll looks at it again
    if not file_utils.is_image_ready(img_path):
        logging.debug(f"image not completely written yet, retry next poll: {img_path}")
        return False

    # add new images (db insert + S3 queue), then make sure the thumb exists
    if not in_db:
        addImageToImagedb(img)
    ensure_thumb(img)

    # mark processed
    processed[img.get_path()] = time.time()
    return True


def add_plate_to_db(images: List[str]):
    global processed

    total = len(images)
    logging.info(f"start add_plate_metadata to db, total images (including thumbs): {total}")

    max_workers = getattr(imgdb_settings, 'THREADPOOL_WORKERS', 5)
    futures = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        # submit all tasks
        for img_path in images:
            futures.append(pool.submit(process_image, img_path))

        # process results as they come in
        done_count = 0
        not_ready = 0
        for fut in as_completed(futures):
            done_count += 1
            try:
                if fut.result() is False:
                    not_ready += 1
            except Exception:
                # cancel remaining tasks
                for other in futures:
                    other.cancel()
                # re-raise so your outer loop blacklists the folder
                raise

            # log progress every 100, and keep the liveness file fresh during long plate dirs
            if done_count % 100 == 0 or done_count == total:
                logging.info(f"images processed (including thumbs): {done_count}/{total}")
                _touch_liveness()

    if not_ready:
        logging.info(f"{not_ready}/{total} images not completely written yet, will retry next poll")
    logging.info("done add_plate_metadata to db")

def update_finished_plate_acquisitions(cutoff_time):
    update_finished_plate_acquisitions_from_cutoff_time(cutoff_time)


def update_finished_plate_acquisitions_from_file():
    global processed

    # first get unfinished acq from database
    unfinished = Database.get_instance().select_unfinished_plate_acq_folder()

    for plate_acq_folder in unfinished:

        # if coordinates.csv file in plate_acq folder, then set finished
        finished_flag_file = os.path.join(plate_acq_folder, "coordinates.csv")
        if os.path.exists(finished_flag_file):
            Database.get_instance().update_acquisition_finished(plate_acq_folder, time.time())


def update_finished_plate_acquisitions_from_cutoff_time(cutoff_time):
    global processed

    # first get unfinished acq from database
    unfinished = Database.get_instance().select_unfinished_plate_acq_folder()

    for plate_acq_folder in unfinished:

        # loop processed images in reverse to see when last file was processed for this unfinished folder
        for img_path in reversed(processed):
            if plate_acq_folder in img_path:
                proc_time = processed[img_path]
                logging.info("proc_time=" + str(proc_time))
                logging.info("cutoff_time=" + str(cutoff_time))
                if proc_time < cutoff_time:
                    Database.get_instance().update_acquisition_finished(plate_acq_folder, cutoff_time)

                # latest proc_time for this acquisition is found, time to break
                break

#
# Main import function
#
def import_plate_images_and_meta(plate_dir: str):
    """
    Main import function
    """

    global processed

    logging.info("start import_plate_images_and_meta: " + str(plate_dir))

    all_images = sorted(file_utils.get_all_image_files(plate_dir))

    # if no images and marker present, bail out and let polling_loop blacklist
    if not all_images:
        marker = os.path.join(plate_dir, "coordinates.csv")
        if os.path.exists(marker):
            logging.info("no images in %s but found marker file, blacklisting", plate_dir)
            raise Exception("No images and marker file present — blacklist this dir")

    # create a new list with only images not in processed dict
    new_images = [img for img in all_images if img not in processed]

    # import images (if later than latest_import_filedate)
    if len(new_images) > 0:
        add_plate_to_db(new_images)

    logging.info("done import_plate_images_and_meta: " + str(plate_dir))
    # mark liveness after finishing one plate directory
    _touch_liveness()


# directories that don't have images or are throwing errors when processed
blacklist: List[str] = [
    '/share/mikro/IMX/MDC_pharmbio/trash/',
    '/share/mikro2/nikon/trash/',
    '/share/mikro2/squid/trash/',
    '/share/mikro3/squid/trash/',
    '/share/mikro4/squid/trash/'
]

# processed filenames and timestamp when processed
processed: Dict[str, float] = {}


def init_db_pool():
    """Connection pool from the settings; used by both the polling loop and --rebuild-thumbs."""
    Database.get_instance().initialize_connection_pool(
        user=imgdb_settings.DB_USER,
        password=imgdb_settings.DB_PASS,
        host=imgdb_settings.DB_HOSTNAME,
        port=imgdb_settings.DB_PORT,
        database=imgdb_settings.DB_NAME
    )


def polling_loop(poll_dirs_margin_days, latest_file_change_margin, sleep_time, proj_root_dirs, exhaustive_initial_poll, continuous_polling):
    init_db_pool()

    # write the liveness file before the first plate dir: a large first dir (e.g. 14k
    # Nikon images, ~8 min) otherwise leaves it missing and the k8s probe kills the pod
    _touch_liveness()

    global processed, blacklist

    is_initial_poll = True

    logging.info("Starting image_monitor polling loop with parameters:")
    logging.info("  poll_dirs_margin_days=%s", poll_dirs_margin_days)
    logging.info("  latest_file_change_margin=%s", latest_file_change_margin)
    logging.info("  poll_interval=%s", sleep_time)
    logging.info("  proj_root_dirs=%s", proj_root_dirs)
    logging.info("  exhaustive_initial_poll=%s", exhaustive_initial_poll)
    logging.info("  continuous_polling=%s", continuous_polling)

    while True:

        logging.info("***")
        logging.info("")
        logging.info("Staring new poll: " + str(datetime.today()))
        logging.info("")
        logging.info("***")
        logging.info("")

        start_loop = time.time()

        now = time.time()
        # create new cutoff time for finished acquisitions / processed dict
        cutoff_time = now - latest_file_change_margin

        # get finished ones from db
        finished_acq_folders = Database.get_instance().select_finished_plate_acq_folder()

        # get all image dirs within root dirs (yields dirs sorted by date, most recent first),
        # pruning finished acquisitions so we don't walk them at all
        for img_dir in file_utils.find_dirs_containing_img_files_recursive_from_list_of_paths(
            proj_root_dirs, skip_dirs=finished_acq_folders
        ):

            logging.debug(f"img_dir: {img_dir}")

            # remove finished acquisitions
            if str(img_dir) in finished_acq_folders:
                logging.debug(f"removed because finished: {img_dir}")
                continue

            # remove old dirs
            if poll_dirs_margin_days > 0:
                margin_seconds = 3600 * 24 * poll_dirs_margin_days
                if is_initial_poll and exhaustive_initial_poll:
                    old_dir_cutoff_epoch = 0  # scan all history on first run
                else:
                    old_dir_cutoff_epoch = now - margin_seconds

                if img_dir.stat().st_mtime < old_dir_cutoff_epoch:
                    logging.debug(f"removed because old: {img_dir} ")
                    continue

            # Initialize the flag for blacklisted items
            is_blacklisted = False
            norm_img_dir = str(img_dir).rstrip('/') + '/'
            for blacklisted_item in blacklist:
                norm_blacklisted = blacklisted_item.rstrip('/') + '/'
                # Treat any directory under a blacklisted root as blacklisted
                if norm_img_dir.startswith(norm_blacklisted):
                    logging.debug(f"removed because blacklisted: {img_dir}")
                    is_blacklisted = True
                    break  # Exit the inner loop as we found a match
            # If the directory is blacklisted, continue with the next img_dir
            if is_blacklisted:
                continue

            try:
                import_plate_images_and_meta(str(img_dir))

            except ChannelMapUnavailable:
                # Nothing can be imported without the database, so this is not a
                # problem with img_dir -- blacklisting it would skip a healthy
                # plate until the process is restarted. Let it out instead: the
                # process exits and the plate is picked up on the next start.
                logging.error("channel_map unreadable, aborting poll: %s", img_dir)
                raise

            except Exception as e:
                logging.exception("Exception in img_dir")
                # add dir to blacklist if there are more than X wrong files in dir
                logging.info(f"Add to blacklist img_dir: {img_dir} ")
                # Ensure trailing slash for consistency
                if norm_img_dir not in [b.rstrip('/') + '/' for b in blacklist]:
                    blacklist.append(norm_img_dir)
                exception_file = os.path.join(imgdb_settings.ERROR_LOG_DIR, "exceptions-last-poll.log")
                with open(exception_file, 'a') as exc_file:
                    exc_file.write(f"Exception, time: {datetime.today()}\n")
                    exc_file.write(f"img_dir: {img_dir}\n")
                    exc_file.write(traceback.format_exc())


        # If time > 60 min (default cutoff_time) since last uploaded from unfinished plate_acquisitions
        # If so update plate_acq to finished
        update_finished_plate_acquisitions(cutoff_time)

        # If latest processed file was longer ago than cutofftime,
        # clear processed dict (mainly to release memory)
        clear_processed = False
        for img_path in reversed(processed):
            proc_time = processed[img_path]
            if proc_time < cutoff_time:
                logging.info("clear processed dict")
                clear_processed = True
            # Only check the last
            break
        if clear_processed:
            processed.clear()

        logging.info("elapsed: " + str(time.time() - start_loop) + " sek")

        # dump blacklist in log dir
        if blacklist:
            logfile = os.path.join(imgdb_settings.ERROR_LOG_DIR, "blacklist.json")
            with open(logfile, 'w') as filehandle:
                json.dump(blacklist, filehandle)

        # Update liveness before sleeping so idle periods still look healthy
        _touch_liveness()

        # Sleep until next polling action
        is_initial_poll = False
        logging.info(f"Going to sleep for: {sleep_time} sek")
        logging.info("")
        time.sleep(sleep_time)

        # TODO could skip sleeping if images were inserted... but difficult then with 2 hour margin (all files would be tried again)

        if continuous_polling != True:
            break

def _rebuild_thumb(img_path: str, overwrite: bool) -> bool:
    """
    Make the thumb for one image. Returns True if a thumb was written.
    Unlike ensure_thumb(), errors are raised so rebuild_thumbs() can count them.
    """
    img_meta = filenames.filename_parser.parse_path_and_file(img_path)
    img = Image.from_meta(img_meta)

    if not wants_thumb(img):
        return False
    if not overwrite and not thumb_missing(img):
        return False

    thumb_path = img.make_thumb_path(imgdb_settings.IMAGES_THUMB_FOLDER)
    logging.debug(f"Make thumb: {thumb_path}")
    image_tools.makeThumb(img.get_path(), thumb_path, overwrite)
    return True


def rebuild_thumbs(plate_dir: str, overwrite: bool = False):
    """
    (Re)create thumbs for all images in plate_dir. Does not touch the images or
    plate_acquisition tables. Errors on single images are logged and skipped.
    """
    logging.info(f"start rebuild_thumbs: {plate_dir} (overwrite={overwrite})")
    images = sorted(file_utils.get_all_image_files(plate_dir))
    total = len(images)
    made = 0
    failed = 0

    max_workers = int(getattr(imgdb_settings, 'THREADPOOL_WORKERS', 5))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_rebuild_thumb, p, overwrite): p for p in images}
        for i, fut in enumerate(as_completed(futures), 1):
            try:
                if fut.result():
                    made += 1
            except ChannelMapUnavailable:
                # nothing can succeed without the db: drop the queued tasks so the
                # with-block doesn't wait for all of them (only running ones finish)
                for other in futures:
                    other.cancel()
                raise
            except Exception:
                failed += 1
                logging.exception(f"Failed making thumb for: {futures[fut]}")
            if i % 500 == 0:
                logging.info(f"rebuild_thumbs progress {plate_dir}: {i}/{total}")

    logging.info(f"done rebuild_thumbs: {plate_dir} images={total} made={made} failed={failed}")
    return failed


def main():

    #
    # Configure logging
    #
    LOG_LEVEL = imgdb_settings.LOG_LEVEL.upper()
    level_logging = getattr(logging, LOG_LEVEL, logging.INFO)  # Default to INFO if unknown
    logging.basicConfig(
        format='%(asctime)s,%(msecs)d %(levelname)-8s [%(filename)s:%(lineno)d] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
        level=level_logging
    )

    rootLogger = logging.getLogger()

    parser = argparse.ArgumentParser(description='Description of your program')

    parser.add_argument('-prd', '--proj-root-dirs', help='Description for xxx argument',
                        default=imgdb_settings.PROJ_ROOT_DIRS)
    parser.add_argument('-cp', '--continuous-polling', help='Description for xxx argument',
                        default=imgdb_settings.CONTINUOUS_POLLING)
    parser.add_argument('-pi', '--poll-interval', help='Description for xxx argument',
                        default=imgdb_settings.POLL_INTERVAL)
    parser.add_argument('-pdmd', '--poll-dirs-margin-days', help='Description for xxx argument',
                        default=imgdb_settings.POLL_DIRS_MARGIN_DAYS)
    parser.add_argument('-eip', '--exhaustive-initial-poll', help='Description for xxx argument',
                        default=imgdb_settings.EXHAUSTIVE_INITIAL_POLL)
    parser.add_argument('-lfcm', '--latest-file-change-margin', help='Description for xxx argument',
                        default=imgdb_settings.LATEST_FILE_CHANGE_MARGIN)
    # parser.add_argument('-ll', '--log-level', help='Description for xxx argument',
    #                    default=imgdb_settings.LOG_LEVEL)
    parser.add_argument('--rebuild-thumbs', nargs='+', metavar='PLATE_ACQ_DIR',
                        help='Only (re)build thumbs for these plate acquisition dirs, then exit (no polling, no db inserts)')
    parser.add_argument('--overwrite-thumbs', action='store_true',
                        help='With --rebuild-thumbs: overwrite existing thumbs instead of only making missing ones')

    args = parser.parse_args()

    logging.debug(args)

    if args.rebuild_thumbs:
        # filename parser reads channel_map from db, so a pool is still needed
        init_db_pool()
        failed = 0
        for plate_dir in args.rebuild_thumbs:
            failed += rebuild_thumbs(plate_dir, overwrite=args.overwrite_thumbs)
        if failed:
            raise SystemExit(f"rebuild_thumbs: {failed} images failed, see log")
        return

    # Normalize CLI / settings types here before passing into the loop
    def _as_int(val, default):
        try:
            return int(val)
        except Exception:
            return default

    def _as_bool(val):
        if isinstance(val, bool):
            return val
        return str(val).lower() == 'true'

    poll_dirs_margin_days    = _as_int(args.poll_dirs_margin_days, imgdb_settings.POLL_DIRS_MARGIN_DAYS)
    latest_file_change_margin = _as_int(args.latest_file_change_margin, imgdb_settings.LATEST_FILE_CHANGE_MARGIN)
    sleep_time               = _as_int(args.poll_interval, imgdb_settings.POLL_INTERVAL)
    exhaustive_initial_poll  = _as_bool(args.exhaustive_initial_poll)
    continuous_polling       = _as_bool(args.continuous_polling)

    proj_root_dirs_arg = args.proj_root_dirs
    if isinstance(proj_root_dirs_arg, str):
        proj_root_dirs = [proj_root_dirs_arg]
    else:
        proj_root_dirs = list(proj_root_dirs_arg)

    polling_loop(poll_dirs_margin_days,
                 latest_file_change_margin,
                 sleep_time,
                 proj_root_dirs,
                 exhaustive_initial_poll,
                 continuous_polling)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        logging.exception("Exception out of script")
        print(traceback.format_exc())
