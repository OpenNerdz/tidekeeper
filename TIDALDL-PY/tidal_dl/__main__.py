import sys
from pathlib import Path


if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from tidal_dl import main
else:
    from . import main
from tidal_dl import updater


if __name__ == "__main__":
    tested = updater.run_self_test(sys.argv[1:])
    if tested is not None:
        raise SystemExit(tested)
    updater.clean_up()
    raise SystemExit(main())
