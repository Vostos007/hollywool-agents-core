"""Срез ExecStart ночного воркера hollywool: stdin → night --keyed --json.

Юнит на хосте не меняем; probe и FIT ссылаются на этот argv (как night_pick).
"""
NIGHT_JEV_MODULE = "orchestration.jev.night"
NIGHT_JEV_ARGV = ["-m", NIGHT_JEV_MODULE, "--keyed", "--json"]
