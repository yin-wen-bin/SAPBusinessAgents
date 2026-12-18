"""Read-only publication migration report; never register a worktree or change configuration."""
import argparse
import json
from pathlib import Path

from sap_business_agents_platform.publication_migration import preflight

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("development", type=Path)
    parser.add_argument("publication_root", type=Path)
    parser.add_argument("--state-db", type=Path, help="Existing state database (opened read-only)")
    parser.add_argument("--reviewed-tests", type=Path, help="Optional independently reviewed test-only paths and exact base, index and worktree SHA-256")
    args = parser.parse_args()
    report = preflight(args.development, args.publication_root, state_db=args.state_db,
                       reviewed_tests=json.loads(args.reviewed_tests.read_bytes()) if args.reviewed_tests else None)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    raise SystemExit(2 if report["blockers"] else 0)
