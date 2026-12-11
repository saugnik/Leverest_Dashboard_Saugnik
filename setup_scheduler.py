"""
Windows Task Scheduler Setup Script
Creates a scheduled task to run the lead agent daily at 9 AM
"""

import os
import subprocess
from pathlib import Path


def setup_task_scheduler():
    """Create Windows Task Scheduler task"""

    working_dir = Path(__file__).parent
    python_path = "python"  # or full path like "C:\\Python311\\python.exe"

    # Task configuration
    task_name = "LeadGenerationAgent"
    run_time = "09:00"

    # PowerShell command to create scheduled task.
    # Use --run-now so each trigger does a single scrape run and exits
    # (correct pattern for Windows Task Scheduler — the scheduler itself
    # owns the daily cadence, the Python process just runs once).
    command = f'''
    $action = New-ScheduledTaskAction -Execute "{python_path}" -Argument '"run_daily.py" "--run-now"' -WorkingDirectory "{working_dir}"
    $trigger = New-ScheduledTaskTrigger -Daily -At {run_time}
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

    Register-ScheduledTask -TaskName "{task_name}" -Action $action -Trigger $trigger -Settings $settings -Description "Lead Generation Agent - Runs daily at 9 AM" -Force
    '''

    try:
        subprocess.run(["powershell", "-Command", command], check=True)
        print(f"Task '{task_name}' created successfully!")
        print(f"Scheduled to run daily at {run_time}")
        return True
    except subprocess.CalledProcessError as e:
        print(f"Failed to create task: {e}")
        print("\nTry running PowerShell as Administrator:")
        print(f'powershell -Command "{command}"')
        return False


def remove_task_scheduler():
    """Remove the scheduled task"""
    task_name = "LeadGenerationAgent"

    try:
        subprocess.run(["schtasks", "/Delete", "/TN", task_name, "/F"], check=True)
        print(f"Task '{task_name}' removed successfully!")
        return True
    except subprocess.CalledProcessError as e:
        print(f"Failed to remove task: {e}")
        return False


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Windows Task Scheduler Setup")
    parser.add_argument("--setup", action="store_true", help="Create scheduled task")
    parser.add_argument("--remove", action="store_true", help="Remove scheduled task")

    args = parser.parse_args()

    if args.remove:
        remove_task_scheduler()
    elif args.setup:
        setup_task_scheduler()
    else:
        print("Usage:")
        print("  python setup_scheduler.py --setup   # Create task")
        print("  python setup_scheduler.py --remove # Remove task")
