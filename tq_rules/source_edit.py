"""One content-addressed edit to an exact UTF-8 byte span."""
import hashlib
import json


def edit_row(operator_set, path, blob, start, end, after, operator, target, depth=-1, basis="compile-check"):
    blob_hash = hashlib.sha256(blob).hexdigest()
    identity = [operator_set, blob_hash, path, start, end, after]
    mutant_id = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return dict(id=mutant_id, path=path, source_hash=blob_hash, function=target.split(".")[-1],
                target=target, start=start, end=end, line=blob.count(b"\n", 0, start) + 1,
                before=blob[start:end].decode("utf-8"), after=after,
                operator=operator, depth=depth, type_basis=basis)
