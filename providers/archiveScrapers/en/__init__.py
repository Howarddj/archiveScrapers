# -*- coding: utf-8 -*-

from . import torrent
from . import direct


def get_torrent():
    return torrent.__all__


def get_hosters():
    return []


def get_adaptive():
    return []


def get_direct():
    return direct.__all__
