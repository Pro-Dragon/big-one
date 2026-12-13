def normalize(reasons):

    if "FILE_DELETE" in reasons:
        return "DELETED"

    if "FILE_CREATE" in reasons:
        return "CREATED"

    if any(reason in reasons for reason in [
        "DATA_OVERWRITE",
        "DATA_EXTEND",
        "DATA_TRUNCATION",
    ]):
        return "MODIFIED"

    return None
