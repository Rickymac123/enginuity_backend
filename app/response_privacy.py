"""Prevent billing data caching and query-string leakage in access logs."""
import logging


class RedactAccessQuery(logging.Filter):
    def filter(self, record):
        # Uvicorn logs (client, method, path-with-query, HTTP version, status).
        if isinstance(record.args, tuple) and len(record.args) == 5:
            args = list(record.args)
            if isinstance(args[2], str):
                args[2] = args[2].split('?', 1)[0]
                record.args = tuple(args)
        return True


def install_access_log_redaction():
    logger = logging.getLogger('uvicorn.access')
    if not any(isinstance(item, RedactAccessQuery) for item in logger.filters):
        logger.addFilter(RedactAccessQuery())


class BillingResponsePrivacy:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or not scope.get('path', '').startswith('/work-billing'):
            return await self.app(scope, receive, send)

        async def private_send(message):
            if message['type'] == 'http.response.start':
                headers = [(key, value) for key, value in message.get('headers', [])
                           if key.lower() not in (b'cache-control', b'referrer-policy')]
                message = {**message, 'headers': headers + [
                    (b'cache-control', b'no-store, no-cache'),
                    (b'referrer-policy', b'no-referrer'),
                ]}
            await send(message)

        await self.app(scope, receive, private_send)
