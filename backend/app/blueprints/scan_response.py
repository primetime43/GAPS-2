from flask import current_app, jsonify

from app.services import movie_store


def _chunks(prefix, rows, dumps, transform):
    # Keep the immutable generation pinned until the WSGI iterator closes.
    yield prefix
    for i, batch in enumerate(movie_store.batches(rows)):
        if transform is not None:
            batch = transform(batch)
        if i:
            yield b','
        yield dumps(batch, separators=(',', ':')).encode()[1:-1]
    yield b']}\n'


def scan_response(progress, *, transform=None):
    rows = progress.get('gaps')
    if not isinstance(rows, movie_store.Rows):
        return jsonify(progress)
    dumps = current_app.json.dumps
    summary = {k: v for k, v in progress.items() if k != 'gaps'}
    prefix = dumps(summary, separators=(',', ':')).encode()[:-1]
    prefix += b',"gaps":[' if summary else b'"gaps":['
    return current_app.response_class(_chunks(prefix, rows, dumps, transform), mimetype='application/json')
