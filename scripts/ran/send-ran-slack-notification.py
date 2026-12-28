#! /usr/bin/env python3
"""Send RAN test report notification to Slack.

Usage:
    python send-ran-report-notification.py \
        --webhook-url <slack_webhook_url> \
        --build <build_version> \
        --job-url <prow_job_url> \
        --reportportal-url-3node <url> \
        --reportportal-url-standard <url>
"""

import os
import sys
import logging
import argparse
import subprocess

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    stream=sys.stdout
)


def construct_message(args):
    """Construct the Slack message for RAN report notification."""
    sections = []

    # Header
    sections.append(f"📊 *Build: {args.build}*")

    # 3-Node MNO section
    if args.reportportal_url_3node:
        section = "\n*3-Node MNO*\n___________"
        section += f"\nSent to Report Portal: {args.reportportal_url_3node}"
        sections.append(section)

    # Standard MNO section
    if args.reportportal_url_standard:
        section = "\n*Standard MNO*\n____________"
        section += f"\nSent to Report Portal: {args.reportportal_url_standard}"
        sections.append(section)

    # ARM MNO section
    if args.reportportal_url_arm_mno:
        section = "\n*ARM MNO*\n____________"
        section += f"\nSent to Report Portal: {args.reportportal_url_arm_mno}"
        sections.append(section)

    # TWO SNO section
    if args.reportportal_url_two_sno:
        section = "\n*Two SNO*\n____________"
        section += f"\nSent to Report Portal: {args.reportportal_url_two_sno}"
        sections.append(section)

    # PTP SNO section
    if args.reportportal_url_ptp_sno:
        section = "\n*PTP SNO*\n____________"
        section += f"\nSent to Report Portal: {args.reportportal_url_ptp_sno}"
        sections.append(section)

    # PTP GM section
    if args.reportportal_url_ptp_gm:
        section = "\n*PTP GM*\n____________"
        section += f"\nSent to Report Portal: {args.reportportal_url_ptp_gm}"
        sections.append(section)

    # SNO Day2 Worker section
    if args.reportportal_url_sno_day2_worker:
        section = "\n*SNO Day2 Worker*\n____________"
        section += f"\nSent to Report Portal: {args.reportportal_url_sno_day2_worker}"
        sections.append(section)

    # ARM IBX section
    if args.reportportal_url_arm_ibx:
        section = "\n*ARM IBX*\n____________"
        section += f"\nSent to Report Portal: {args.reportportal_url_arm_ibx}"
        sections.append(section)

    # IBU section
    if args.reportportal_url_ibu:
        section = "\n*IBU*\n____________"
        section += f"\nSent to Report Portal: {args.reportportal_url_ibu}"
        sections.append(section)

    # IBI section
    if args.reportportal_url_ibi:
        section = "\n*IBI*\n____________"
        section += f"\nSent to Report Portal: {args.reportportal_url_ibi}"
        sections.append(section)

    # O-RAN section
    if args.reportportal_url_oran:
        section = "\n*O-RAN*\n____________"
        section += f"\nSent to Report Portal: {args.reportportal_url_oran}"
        sections.append(section)

    # Footer with Prow job URL
    if args.job_url:
        sections.append(f"\nProw Job: {args.job_url}")

    return "\n".join(sections)


def send_to_slack(webhook_url, message):
    """Send message to Slack using send-slack-notification.py script."""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    scripts_dir = os.path.dirname(script_dir)
    notification_script = os.path.join(scripts_dir, "slack-notification", "send-slack-notification.py")

    cmd = [
        sys.executable,
        notification_script,
        "--webhook-url", webhook_url,
        "--custom-message", message
    ]

    try:
        logging.info("Sending notification to Slack...")
        result = subprocess.run(cmd, check=True, capture_output=True, text=True)
        if result.stdout:
            logging.info(result.stdout)
        logging.info("Message sent to Slack successfully!")
        return True
    except subprocess.CalledProcessError as e:
        logging.error(f"Failed to send message: {e}")
        if e.stderr:
            logging.error(e.stderr)
        return False
    except FileNotFoundError:
        logging.error(f"Could not find script: {notification_script}")
        return False


def parse_arguments():
    parser = argparse.ArgumentParser(description="Send RAN test report notification to Slack")
    parser.add_argument("--webhook-url", required=True, help="Slack webhook URL")
    parser.add_argument("--build", required=True, help="OCP build version")
    # Accepted for compatibility with the reporting step, which still passes
    # it. Polarion reporting was retired in favour of Report Portal.
    parser.add_argument("--polarion-url", required=False, default="",
                        help=argparse.SUPPRESS)
    parser.add_argument("--job-url", required=True, help="Prow job URL for 'more info' link")
    parser.add_argument("--reportportal-url-3node", required=False, help="Report Portal URL for 3-node")
    parser.add_argument("--reportportal-url-standard", required=False, help="Report Portal URL for standard")
    parser.add_argument("--reportportal-url-arm-mno", required=False, help="Report Portal URL for ARM MNO")
    parser.add_argument("--reportportal-url-two-sno", required=False, help="Report Portal URL for Two SNO")
    parser.add_argument("--reportportal-url-ptp-sno", required=False, help="Report Portal URL for PTP SNO")
    parser.add_argument("--reportportal-url-ptp-gm", required=False, help="Report Portal URL for PTP GM")
    parser.add_argument("--reportportal-url-sno-day2-worker", required=False,
                        help="Report Portal URL for SNO Day2 Worker")
    parser.add_argument("--reportportal-url-arm-ibx", required=False, help="Report Portal URL for ARM IBX")
    parser.add_argument("--reportportal-url-ibu", required=False, help="Report Portal URL for IBU")
    parser.add_argument("--reportportal-url-ibi", required=False, help="Report Portal URL for IBI")
    parser.add_argument("--reportportal-url-oran", required=False, help="Report Portal URL for O-RAN")
    return parser.parse_args()


def main():
    args = parse_arguments()
    message = construct_message(args)

    logging.info(f"Constructed message:\n{message}")

    if not send_to_slack(args.webhook_url, message):
        sys.exit(1)


if __name__ == "__main__":
    main()
