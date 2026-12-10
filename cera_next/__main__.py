"""Launch Cera directly into the desktop interface.

Run:  python -m cera_next
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _ensure_venv() -> None:
    """Re-exec inside .venv when the user runs system Python by accident."""
    if getattr(sys,'frozen',False) or sys.prefix != sys.base_prefix:
        return
    venv_python = ROOT / ".venv" / "Scripts" / "python.exe"
    if venv_python.exists() and Path(sys.executable).resolve() != venv_python.resolve():
        raise SystemExit(subprocess.call([str(venv_python), "-m", "cera_next", *sys.argv[1:]]))


def main() -> None:
    import multiprocessing
    multiprocessing.freeze_support()
    _ensure_venv()
    if '--native-aec-smoke' in sys.argv:
        from cera_next.package_smoke import native_aec_probe
        raise SystemExit(native_aec_probe())
    if '--package-smoke' in sys.argv:
        from cera_next.package_smoke import run
        raise SystemExit(run())
    if len(sys.argv)==3 and sys.argv[1]=='--check-version':
        from cera_next.maintenance import check_version
        from cera_next.security import redact
        try:
            print(check_version(sys.argv[2]))
        except Exception as exc:
            print('Version check failed: '+type(exc).__name__)
            raise SystemExit(1)
        raise SystemExit(0)
    if len(sys.argv)==3 and sys.argv[1]=='--autostart':
        from cera_next.maintenance import startup_registration
        mode=sys.argv[2]
        if mode not in ('enable','disable','status'): raise SystemExit('Use enable, disable or status')
        print('Cera auto-start enabled:',startup_registration(None if mode=='status' else mode=='enable'))
        raise SystemExit(0)
    if '--self-check' in sys.argv:
        from cera_next.diagnostics import formatted_check
        print(formatted_check())
        raise SystemExit(0)
    from cera_next.ui.main_window import run

    raise SystemExit(run())


if __name__ == "__main__":
    main()
