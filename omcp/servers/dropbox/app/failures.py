# Copyright 2024 Øivind Loe
# SPDX-License-Identifier: Apache-2.0
# Licensed under the Apache License, Version 2.0 (the "License");
# See LICENSE file or http://www.apache.org/licenses/LICENSE-2.0 for details.
# ~
"""Stable Dropbox MCP failure codes and messages."""

INVALID_INPUT_PATH = 'Dropbox path is invalid'
INVALID_INPUT_CURSOR = 'Dropbox cursor is invalid'
INVALID_INPUT_FOLDER_DELETE = 'Dropbox delete accepts a file'
INVALID_INPUT_DESTINATION_EXISTS = 'Dropbox path already exists'
NOT_FOUND = 'Dropbox path was not found'
AUTH_CONFIGURATION = 'Dropbox credentials are not configured'
AUTH_CONFIGURATION_SCOPE = (
    'Dropbox app is missing files.metadata.read, files.metadata.write, files.content.read, or files.content.write'
)
DOWNLOAD_NOT_CONFIGURED = 'Dropbox download is not configured'
UPLOAD_NOT_CONFIGURED = 'Dropbox upload is not configured'
TRANSFER_BUSY = 'Dropbox transfer is busy'
TRANSFER_UNAUTHORIZED = 'Dropbox transfer ticket is not valid'
DOWNLOAD_TOO_LARGE = 'Dropbox download exceeds the size limit'
UPLOAD_TOO_LARGE = 'Dropbox upload exceeds the size limit'
TRANSFER_TIMEOUT = 'Dropbox transfer timed out'
API_FAILURE = 'Dropbox operation failed'


class DropboxFailure(Exception):
    """Tool or route failure with a stable code and message."""

    def __init__(self, code: str, message: str) -> None:
        """Store the envelope fields without interpolating caller input into ``message``."""
        super().__init__(message)
        self.code = code
        self.message = message


def dropbox_http_message(status: int) -> str:
    """Return the fixed HTTP failure text for one Dropbox status code."""
    return f'Dropbox request failed (HTTP {status})'
