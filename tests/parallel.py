"""Run the whole suite with one process per test file, several files at once.

    python3 tests/parallel.py [-j N]

It runs exactly the tests `python3 -m unittest discover -s tests` runs (each
file through `discover -p <file>`), so either command is a full run. Files
start largest first, so the slowest ones don't start last. Prints one line per
file, the full output of any file that fails, and exits non-zero if any did.
"""

import argparse
import concurrent.futures
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def test_files():
    names = [n for n in os.listdir(HERE) if n.startswith("test") and n.endswith(".py")]
    return sorted(names, key=lambda n: -os.path.getsize(os.path.join(HERE, n)))


def run_file(name):
    start = time.monotonic()
    proc = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", name],
                          cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          universal_newlines=True)
    return name, proc.returncode, proc.stdout, time.monotonic() - start


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 4,
                    help="files to run at once (default: the number of CPUs)")
    a = ap.parse_args(argv)
    start = time.monotonic()
    failed = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, a.jobs)) as pool:
        for name, rc, out, secs in pool.map(run_file, test_files()):
            tail = [l for l in out.splitlines() if l.startswith("Ran ")]
            print("%-26s %6.1fs  %s  %s" % (name, secs, tail[-1] if tail else "", "ok" if rc == 0 else "FAILED"))
            if rc != 0:
                failed.append((name, out))
    for name, out in failed:
        print("\n===== %s =====\n%s" % (name, out))
    print("\n%d file(s) failed; %.1fs in all" % (len(failed), time.monotonic() - start) if failed
          else "\nall passed; %.1fs in all" % (time.monotonic() - start))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
