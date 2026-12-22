"""Offline, explicit recovery of the Push identity from an encrypted backup."""
import argparse
import base64
import binascii
import getpass
import sys
import warnings

from backups import restore_push_key


def main(argv=None):
    parser=argparse.ArgumentParser(description='Restore a Push private key from an encrypted FlowSync backup.')
    parser.add_argument('archive',help='Encrypted FlowSync backup ZIP')
    parser.add_argument('destination',help='New private-key file path; existing files are never replaced')
    parser.add_argument('--worker-stopped',action='store_true',help='Confirm the FlowSync service and Push worker are stopped')
    args=parser.parse_args(argv)
    if not args.worker_stopped:
        print('Stop FlowSync and its Push worker before recovery; then provide --worker-stopped.',file=sys.stderr)
        return 2
    if not sys.stdin.isatty():
        print('An interactive terminal is required for the backup recovery key.',file=sys.stderr)
        return 2
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error',getpass.GetPassWarning)
            encoded=getpass.getpass('Backup recovery key (Base64; input hidden): ')
        key=base64.b64decode(encoded,validate=True)
        if len(key)<32:raise ValueError('Invalid recovery key')
        restore_push_key(args.archive,key,args.destination)
    except (ValueError,binascii.Error,EOFError,KeyboardInterrupt):
        print('Recovery failed. Check the backup and recovery key; no existing file was replaced.',file=sys.stderr)
        return 1
    except Exception:
        print('Recovery failed. No existing file was replaced; a newly created incomplete file may require review.',file=sys.stderr)
        return 1
    print('Push key recovered to a new file. Delivery has not been verified.')
    return 0


if __name__=='__main__':
    raise SystemExit(main())
