"""An isolated, short-lived Batfish network for each run or grading, and a fingerprint for a set of files."""

import hashlib
import json
from contextlib import contextmanager

from pybatfish.client.session import Session


@contextmanager
def network(host):
    bf = Session(host=host)
    name = bf.set_network(prefix="verifier_eval_")
    try:
        yield bf
    finally:
        bf.delete_network(name)


def digest(files):
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
