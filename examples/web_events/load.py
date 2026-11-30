"""Run a .sql file against events.duckdb:  python3 load.py seed.sql"""
import sys

import duckdb

con = duckdb.connect("events.duckdb")
con.execute(open(sys.argv[1]).read())
con.close()
