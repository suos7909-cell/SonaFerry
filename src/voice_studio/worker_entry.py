"""Entry point executed by the selected embedded Python, never by the GUI."""
import argparse
import os
import sys
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--app-root", required=True)
parser.add_argument("--extra-packages", default="")
args = parser.parse_args()
resource_root = Path(args.app_root)
sys.path.insert(0, str(resource_root / "src"))
sys.path.insert(1, str(resource_root / "engine"))
if args.extra_packages:
    sys.path.append(args.extra_packages)
sys.path.append(str(resource_root / "worker_vendor"))
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ['OPENBLAS_NUM_THREADS'] = '1'
os.environ['OMP_NUM_THREADS'] = '1'
os.environ['MKL_NUM_THREADS'] = '1'
os.environ['OMP_WAIT_POLICY'] = 'PASSIVE'
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")
sys.stdin.reconfigure(encoding="utf-8", errors="replace")
from voice_studio.worker import main

main()
