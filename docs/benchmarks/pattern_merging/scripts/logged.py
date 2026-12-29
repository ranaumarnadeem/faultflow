"""logged.py <context file> <ff.py arguments>: ff.py with the info log on, which has
the pattern counts of each compaction step. Keeps what check.py needs to rebuild the
scan context."""

import logging
import pickle
import sys

from faultflow.cli import main
from faultflow.scan import detection_pipeline

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stdout
)
build = detection_pipeline.build_scan_pipeline_context


def recorded(*args, **kwargs):
    with open(sys.argv[1], "wb") as out:
        pickle.dump((args, kwargs), out)
    return build(*args, **kwargs)


detection_pipeline.build_scan_pipeline_context = recorded
sys.exit(main(sys.argv[2:]))
