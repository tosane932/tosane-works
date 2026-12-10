"""PostgreSQL release numbers and the verified 18.7 archive compatibility rule."""

import re


SUPPORTED_MAJOR = 18
ATTRIBUTE_VERSION_RELEASE = (18, 7)
VERSION = re.compile(r"[1-9][0-9]{0,2}\.(?:0|[1-9][0-9]?)")
ARCHIVE_VERSION = re.compile(
    rb"^;[ \t]*Dumped (from database|by pg_dump) version:[ \t]*"
    rb"([0-9]{1,3}(?:\.[0-9]{1,3}){0,2})(?=[ \t\r\n]|$)", re.MULTILINE,
)


def release(value):
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise ValueError("Cannot identify a PostgreSQL release")
    major, minor = value.split(".")
    if int(major) < 10:
        raise ValueError("Unsupported PostgreSQL release format")
    return int(major), int(minor)


def server_release(number):
    if type(number) is not int:
        raise ValueError("Invalid PostgreSQL server_version_num")
    major, minor = divmod(number, 10000)
    version = f"{major}.{minor}"
    release(version)
    return version


def client_release(tool, output):
    match = re.fullmatch(rf"{re.escape(tool)} \(PostgreSQL\) ([0-9]+\.[0-9]+)(?:[ \t].*)?", output)
    if not match:
        raise ValueError("Cannot identify the PostgreSQL client release")
    release(match[1])
    return match[1]


def archive_versions(listing):
    labels = {b"from database": "source_version", b"by pg_dump": "pg_dump_version"}
    return {labels[origin]: version.decode("ascii") for origin, version in ARCHIVE_VERSION.findall(listing)}


def uses_legacy_attribute_dump(source, dump):
    # 18.7 introduced the internal pg_attver option. Older 18.x pg_dump
    # writes it into ordinary ALTER COLUMN SET SQL instead of filtering it.
    source_version, dump_version = release(source), release(dump)
    return (
        source_version[0] == dump_version[0] == SUPPORTED_MAJOR
        and source_version >= ATTRIBUTE_VERSION_RELEASE > dump_version
    )
