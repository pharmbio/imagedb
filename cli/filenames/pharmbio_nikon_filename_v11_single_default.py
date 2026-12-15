import re
import os
import logging
import datetime

# Adopted from: https://github.com/HASTE-project/haste-image-analysis-container2/tree/master/haste/image_analysis_container2/filenames
#
# file example
#
# /share/mikro2/nikon/spheroid-test/pilot10-spheroid-P1-9/Well-J18-z1-CONC.ome.tiff
#
#

__pattern_path_and_file = re.compile(
    r'^'
    r'.*/nikon/'                         # any until /nikon/
    r'(?P<project>.*?)/'
    r'(?P<plate>.*?)/'
    r'(?:(?P<year>[0-9]{4})(?P<month>[0-9]{2})(?P<day>[0-9]{2})_[0-9]{6}_[0-9]{3}/)?'  # optional date folder YYYYMMDD_HHMMSS_mmm
    r'(?:(?P<mag>[0-9]+x)[^/]*/)?'       # optional magnification subdir, e.g. 20x/, 4x/, 20x_processed/
    r'Well-(?P<row>[A-Z])(?P<col>[0-9]+)'
    r'(?:-s(?P<site>[0-9]+))?'           # optional site, e.g. Well-C09-s0-z0-CONC.ome.tiff
    r'(?:-z(?P<z>[0-9]+))?'              # optional z, e.g. Well-E19-z7-CONC.ome.tiff or Well-P07-SYTO.ome.tiff
    r'-(?P<channel>.*)\.ome(?P<ext>.*(\..*))'
    ,
    re.IGNORECASE
)


def parse_path_and_file(path):
 # If something errors (file not parsable with this parser, then exception and return None)
 try:
  match = re.search(__pattern_path_and_file, path)

  logging.debug(f'match: {match}')

  if match is None:
    return None

  logging.debug(f'match: {match.groups() }')

  row = match.group('row')
  col = int(match.group('col'))
  well = f'{row}{col:02d}'

  # z and site are optional in some filename variants
  z = int(match.group('z')) if match.group('z') else 0
  site = int(match.group('site')) if match.group('site') else 0

  channel_name = match.group('channel')
  channels = ['MITO', 'PHAandWGA', 'HOECHST', 'SYTO', 'CONC']
  channel_pos = channels.index(channel_name) + 1

  # Optional magnification captured from the path, e.g. "20x"
  magnification = match.group('mag') if match.group('mag') else 'x'

  # Parse date from date folder if present, otherwise fall back to file creation time
  if match.group('year'):
      year = int(match.group('year'))
      month = int(match.group('month'))
      day = int(match.group('day'))
  else:
      c_time = os.path.getctime(path)
      date_create = datetime.datetime.fromtimestamp(c_time)
      year = date_create.year
      month = date_create.month
      day = date_create.day

  # Plate acquisition name: if a date folder exists, use plate + "_" + <actual date-folder> +
  # optional "_" + magnification subdir. Otherwise, fall back to the full path (legacy behaviour).
  plate = match.group('plate')
  if match.group('year'):
      magnification_dir = ''
      if match.group('mag'):
          magnification_dir = os.path.basename(os.path.dirname(path))

      # Actual date folder name between plate and magnification/filename
      if magnification_dir:
          date_folder = os.path.basename(os.path.dirname(os.path.dirname(path)))
      else:
          date_folder = os.path.basename(os.path.dirname(path))

      if magnification_dir:
          plate_acq_name = f'{plate}_{date_folder}_{magnification_dir}'
      else:
          plate_acq_name = f'{plate}_{date_folder}'
  else:
      plate_acq_name = path

  metadata = {
      'path': path,
      'filename': os.path.basename(path),
      'date_year': year,
      'date_month': month,
      'date_day_of_month': day,
      'project': match.group('project'),
      'magnification': magnification,
      'plate': plate,
      'plate_acq_name': plate_acq_name,
      'well': well,
      'wellsample': site,
      'z': z,
      'channel': channel_pos,
      'is_thumbnail': False,
      'guid': None,
      'extension': match.group('ext'),
      'timepoint': 1,
      'channel_map_id': 25,
      'microscope': "nikon",
      'parser': os.path.basename(__file__)
  }

  return metadata

 except:
    logging.exception("exception")
    logging.debug("could not parse")
    return None


if __name__ == '__main__':
    # Configure logging
    #
    logging.basicConfig(format='%(asctime)s,%(msecs)d %(levelname)-8s [%(filename)s:%(lineno)d] %(message)s',
                        datefmt='%H:%M:%S',
                        level=logging.DEBUG)


    # retval = parse_path_and_file(
    #     "/share/mikro2/nikon/spheroid-test/pilot10-spheroid-P1-9/Well-J18-z1-CONC.ome.tiff")
    # print("retval = " + str(retval))

    # retval = parse_path_and_file(
    #     "/share/mikro2/nikon/Erica/Neuroblastoma/SiMaSpheres48hBoNT-A-C/Well-P01-z11-PHAandWGA.ome.tiff")
    # print("retval = " + str(retval))

    # retval = parse_path_and_file(
    #     "/share/mikro2/nikon/organoids/test_storage/20260115_164715_750/20x/Well-J12-z4-SYTO.ome.tiff")
    # print("retval = " + str(retval))

    retval = parse_path_and_file(
        "/share/mikro2/nikon/organoids/pilot3_withoutWGA_01BSA_run2/20260115_165013_732/20x/Well-E19-z7-CONC.ome.tiff")
    print("retval = " + str(retval))

    retval = parse_path_and_file(
        "/share/mikro2/nikon/benchmark3D/PB100174/20261110_141021_985/4x/Well-P07-SYTO.ome.tiff")
    print("retval = " + str(retval))

    retval = parse_path_and_file(
        "/share/mikro2/nikon/organoids/pilot3_withoutWGA_01BSA_run2/20260115_165013_732/20x_processed/Well-E19-z7-CONC.ome.tiff")
    print("retval = " + str(retval))

    retval = parse_path_and_file(
        "/share/mikro2/nikon/spheroids-revsion/colo8-sectant-P2-stained-six-v2/Well-P18-z15-HOECHST.ome.tiff")
    print("retval = " + str(retval))

    retval = parse_path_and_file(
        "/share/mikro2/nikon/benchmark3D/PB100175/20261112_125724_376/4x/Well-C02-SYTO.ome.tiff")
    print("retval = " + str(retval))

    retval = parse_path_and_file(
        "/share/mikro2/nikon/benchmark3D/PB100175/20261112_125724_376/20x/Well-C02-z2-MITO.ome.tiff")
    print("retval = " + str(retval))

    retval = parse_path_and_file(
        "/share/mikro2/nikon/Organoids_LMG/Corning3830/Stained/20261209_154016_205/10x/Well-C09-s2-z13-PHAandWGA.ome.tiff")
    print("retval = " + str(retval))






