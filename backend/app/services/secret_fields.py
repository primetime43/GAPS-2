MASKED_SECRET = '••••••'


def mask_secret(value):
    return MASKED_SECRET if value else ''


def keep_stored_secret(value, stored):
    return stored if value == MASKED_SECRET else value
