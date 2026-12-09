import os
import sys
from urllib.parse import urlsplit, urlunsplit
import requests


def main() -> int:
    if '--alert-test' in sys.argv:
        print('CONTROLLED ALERT TEST: intentional failure; no application requests made')
        return 1
    url = os.environ.get('CRON_TARGET_URL')
    secret = os.environ.get('REMINDER_JOB_SECRET')
    if not url or not secret:
        print('Missing cron configuration')
        return 2
    parts = urlsplit(url)
    base = urlunsplit((parts.scheme, parts.netloc, '', '', ''))
    failed = False
    try:
        response = requests.post(url, headers={'X-Job-Secret': secret}, timeout=60)
        response.raise_for_status()
        failed = bool(response.json().get('failed', 0))
        print('Notifications:', 'failed' if failed else 'ok')
    except (requests.RequestException, ValueError):
        print('Notification job failed')
        failed = True
    try:
        response = requests.post(base + '/internal/jobs/private-backup',
                                 headers={'X-Job-Secret': secret}, timeout=300)
        response.raise_for_status()
        result = response.json()
        if result.get('status') not in ('verified', 'already_verified', 'busy'):
            raise ValueError('Backup not enabled or unexpected response')
        print('Private backup:', result['status'], result.get('day', ''))
    except (requests.RequestException, ValueError):
        print('Private backup failed')
        failed = True
    for label, endpoint in (
        ('Backend health', base + '/health'),
        ('Public website', 'https://www.contractpros.co.uk/api/version'),
    ):
        try:
            response = requests.get(endpoint, timeout=20)
            response.raise_for_status()
            if response.json().get('ok') is not True:
                raise ValueError('Unhealthy response')
            print(label + ': ok')
        except (requests.RequestException, ValueError):
            print(label + ': failed')
            failed = True
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
