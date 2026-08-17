"""Structured logging for the converter API.

Emits one JSON object per line on stdout with the `severity` and `message` fields
Cloud Logging expects, so every request can be traced by its id and every
converter warning is searchable after the fact. Set LOG_FORMAT=text for
human-readable local output.
"""

import contextvars
import json
import logging
import os
import re
import sys
import time
import uuid

request_id_var = contextvars.ContextVar('request_id', default='')

# Cloud Logging severities: https://cloud.google.com/logging/docs/reference/v2/rest/v2/LogEntry
_SEVERITY = {
    logging.DEBUG: 'DEBUG',
    logging.INFO: 'INFO',
    logging.WARNING: 'WARNING',
    logging.ERROR: 'ERROR',
    logging.CRITICAL: 'CRITICAL',
}

_ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')

_RESERVED = set(logging.LogRecord('', 0, '', 0, '', (), None).__dict__) | {
    'message', 'asctime', 'taskName'}


def strip_ansi(text):
    """usdzconvert colours its output; the escape codes are noise in a log store."""
    return _ANSI_RE.sub('', text or '')


def new_request_id():
    return uuid.uuid4().hex[:16]


def set_request_id(request_id):
    request_id_var.set(request_id or '')
    return request_id


def get_request_id():
    return request_id_var.get()


class JsonFormatter(logging.Formatter):
    def format(self, record):
        payload = {
            'severity': _SEVERITY.get(record.levelno, 'DEFAULT'),
            'message': strip_ansi(record.getMessage()),
            'logger': record.name,
            'timestamp': time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(record.created))
                         + '.%03dZ' % (record.msecs,),
        }
        request_id = request_id_var.get()
        if request_id:
            payload['requestId'] = request_id
        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith('_'):
                payload[key] = value
        if record.exc_info:
            payload['exception'] = strip_ansi(self.formatException(record.exc_info))
        return json.dumps(payload, default=str)


class TextFormatter(logging.Formatter):
    def format(self, record):
        request_id = request_id_var.get()
        prefix = f"[{request_id}] " if request_id else ''
        extras = {k: v for k, v in record.__dict__.items()
                  if k not in _RESERVED and not k.startswith('_')}
        suffix = (' ' + json.dumps(extras, default=str)) if extras else ''
        base = '%s %-8s %s%s%s' % (
            time.strftime('%H:%M:%S', time.localtime(record.created)),
            record.levelname, prefix, strip_ansi(record.getMessage()), suffix)
        if record.exc_info:
            base += '\n' + strip_ansi(self.formatException(record.exc_info))
        return base


def configure_logging():
    """Install the root handler. Safe to call more than once."""
    level = os.environ.get('LOG_LEVEL', 'INFO').upper()
    use_json = os.environ.get('LOG_FORMAT', 'json').lower() != 'text'

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if use_json else TextFormatter())

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(getattr(logging, level, logging.INFO))

    # Gunicorn installs its own handlers; route them through ours instead.
    for name in ('gunicorn.error', 'gunicorn.access', 'werkzeug'):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True

    return root


# logging refuses `extra` keys that collide with LogRecord's own attributes, and
# raises while building the record -- so a stray field name would turn a log call
# into a 500. Callers should not have to know the reserved list.
_RENAMED_FIELDS = {
    'filename': 'fileName',
    'module': 'moduleName',
    'name': 'objectName',
    'message': 'text',
    'msg': 'text',
    'args': 'arguments',
    'levelname': 'level',
    'levelno': 'levelNumber',
    'pathname': 'sourcePath',
    'lineno': 'sourceLine',
    'funcName': 'function',
    'created': 'createdAt',
    'msecs': 'ms',
    'relativeCreated': 'relativeMs',
    'thread': 'threadId',
    'threadName': 'thread',
    'process': 'processId',
    'processName': 'processLabel',
    'exc_info': 'exception',
    'exc_text': 'exceptionText',
    'stack_info': 'stack',
    'taskName': 'task',
    'asctime': 'timeText',
}


def safe_extra(fields):
    if not fields:
        return fields
    cleaned = {}
    for key, value in fields.items():
        if key in _RESERVED:
            key = _RENAMED_FIELDS.get(key, key + 'Field')
        cleaned[key] = value
    return cleaned


class _FieldSafeLogger(logging.LoggerAdapter):
    def process(self, msg, kwargs):
        if kwargs.get('extra'):
            kwargs['extra'] = safe_extra(kwargs['extra'])
        return msg, kwargs


def get_logger(name='converter'):
    return _FieldSafeLogger(logging.getLogger(name), {})


class Stopwatch:
    """Times a stage and logs its duration.

    with Stopwatch(log, 'convert', model='chair.glb'):
        ...
    """

    def __init__(self, logger, stage, level=logging.INFO, sink=None, **fields):
        self.logger = logger
        self.stage = stage
        self.level = level
        # Optional dict collecting {stage: ms}, reported back to the caller.
        self.sink = sink
        self.fields = fields
        self.started = 0.0
        self.ms = 0
        # Set inside the block when the stage returned a failure result rather
        # than raising, so the log does not claim it completed.
        self.failed = False

    def __enter__(self):
        self.started = time.time()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.ms = int((time.time() - self.started) * 1000)
        if self.sink is not None:
            self.sink[self.stage] = self.ms
        fields = dict(self.fields, stage=self.stage, durationMs=self.ms)
        if exc_type is not None:
            self.logger.error('%s failed: %s', self.stage, exc, extra=fields)
        elif self.failed:
            self.logger.warning('%s did not succeed', self.stage, extra=fields)
        else:
            self.logger.log(self.level, '%s completed', self.stage, extra=fields)
        return False
