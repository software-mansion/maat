# Ma'at Project Guidelines

## Overview

Ma'at tests compatibility and detects regressions when making changes to the Cairo toolchain by
running experiments on Cairo ecosystem projects using Docker containers.

## Key Structure

- `src/maat/`: Main package with CLI, models, and core functionality
  - `model.py`: Core data models
  - `workflow.py`: Predefined workflows for operations
  - `ecosystem/`: Cairo ecosystem project management
  - `report/`: Report generation, metrics, and analysis
  - `runner/`: Experiment execution engines
  - `agent/`: Docker container configuration
  - `utils/`: Helper utilities
  - `web/`: Web interface components
  - `triage/`: Automated report triage (pivots, diff, LLM via local Claude Code or Codex, analysis page); see `docs/triage.md`
  - `workspace.py`: Workspace management
- `docs/`: Documentation
- `reports/`: Experiment reports storage
- `workspaces/`: Cairo ecosystem project definitions
- `checkouts/`: Local copies of ecosystem projects

## Guidelines

1. No automated tests exist; verify CLI commands work as expected
2. Avoid `./maat run-local` (very slow); use `./maat reanalyse --all` for analysis work
3. Use Pydantic V2 models, PEP 8 style, type hints, and proper docstrings
4. Maintain Docker compatibility and consistent JSON report formats (with sorted lists)

## Notes

This project uses the Click library.
All `./maat COMMAND` commands are defined as functions (`-` becomes `_`) in `src/maat/__init__.py`.

To build the frontend, run `npm --prefix frontend run dev &`. This command will start the Vite
dev server. Remember to kill this process afterwards!
