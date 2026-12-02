import subprocess
import sys
from pathlib import Path


def test_siteapi_does_not_load_telegram_stack():
    # The main test process already imports bot routes, so check a fresh process.
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import src.api.main; "
            "assert not any(n == 'aiogram' or n.startswith('aiogram.') for n in sys.modules); "
            "assert 'src.handlers' not in sys.modules",
        ],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=12,
    )
