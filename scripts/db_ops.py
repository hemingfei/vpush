"""Run V Push maintenance from the source checkout."""
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db_ops import main

if __name__ == "__main__":
    main()
