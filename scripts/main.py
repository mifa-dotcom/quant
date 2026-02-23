from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path


def run_step(step_name: str, command: list[str], cwd: Path, env: dict[str, str] | None = None) -> None:
    print(f"[RUN] {step_name}: {' '.join(command)}")
    completed = subprocess.run(command, cwd=str(cwd), check=False, env=env)
    if completed.returncode != 0:
        raise RuntimeError(f"{step_name} failed with exit code {completed.returncode}")
    print(f"[OK ] {step_name}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="A-share quant pipeline scheduler")
    parser.add_argument("--base-dir", default=r"E:\a_shujuhuice", help="project root directory")
    parser.add_argument("--code", default=None, help="single code for quick pipeline, e.g. 000001")
    parser.add_argument("--fetch-limit", type=int, default=50, help="limit symbols in fetch stage")
    parser.add_argument("--factor-limit", type=int, default=200, help="limit symbols in factor stage")
    parser.add_argument("--pick-datetime", default=None, help="picker datetime, e.g. 2025-01-02 10:00:00")
    parser.add_argument("--backtest-start", default="2025-01-01", help="backtest segment start")
    parser.add_argument("--backtest-end", default="2025-12-31", help="backtest segment end")
    parser.add_argument("--proxy", default=None, help="proxy url, e.g. http://127.0.0.1:10808")
    parser.add_argument("--skip-fetch", action="store_true", help="skip fetch stage")
    parser.add_argument("--skip-factor", action="store_true", help="skip factor stage")
    parser.add_argument("--skip-pick", action="store_true", help="skip pick stage")
    parser.add_argument("--skip-backtest", action="store_true", help="skip backtest stage")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    base_dir = Path(args.base_dir)
    scripts_dir = base_dir / "scripts"
    python_exe = sys.executable
    run_env = os.environ.copy()
    if args.proxy:
        run_env["HTTP_PROXY"] = args.proxy
        run_env["HTTPS_PROXY"] = args.proxy

    if not args.skip_fetch:
        fetch_cmd = [python_exe, str(scripts_dir / "01_data_fetcher.py"), "--base-dir", args.base_dir]
        if args.proxy:
            fetch_cmd += ["--proxy", args.proxy]
        if args.code:
            fetch_cmd += ["--code", args.code]
        else:
            fetch_cmd += ["--limit", str(args.fetch_limit)]
        run_step("data_fetch", fetch_cmd, cwd=base_dir, env=run_env)

    if not args.skip_factor:
        factor_cmd = [python_exe, str(scripts_dir / "02_factor_calculator.py"), "--base-dir", args.base_dir]
        if args.code:
            factor_cmd += ["--code", args.code]
        else:
            factor_cmd += ["--limit", str(args.factor_limit)]
        run_step("factor_calc", factor_cmd, cwd=base_dir, env=run_env)

    if not args.skip_pick:
        pick_datetime = args.pick_datetime or f"{args.backtest_start} 10:00:00"
        pick_cmd = [
            python_exe,
            str(scripts_dir / "03_stock_picker.py"),
            "--base-dir",
            args.base_dir,
            "--datetime",
            pick_datetime,
        ]
        run_step("stock_pick", pick_cmd, cwd=base_dir, env=run_env)

    if not args.skip_backtest:
        backtest_cmd = [
            python_exe,
            str(scripts_dir / "04_backtest_engine.py"),
            "--base-dir",
            args.base_dir,
            "--start-date",
            args.backtest_start,
            "--end-date",
            args.backtest_end,
        ]
        if args.code:
            backtest_cmd += ["--code", args.code]
        else:
            backtest_cmd += ["--limit", "200"]
        run_step("backtest", backtest_cmd, cwd=base_dir, env=run_env)

    print("pipeline finished")


if __name__ == "__main__":
    main()
