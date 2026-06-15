#!/usr/bin/env python
import os
import sys

import helpers.date_helper
import helpers.file_helper
import helpers.string_helper
import helpers.validation_helper


def main():
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
    from django.core.management import execute_from_command_line
    execute_from_command_line(sys.argv)


if __name__ == '__main__':
    main()
