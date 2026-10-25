import pytest
from sql_guard import validate_readonly_query as check


@pytest.mark.parametrize("query", [
    "SELECT count(*) FROM employee",
    "select * from employee;",
    "SELECT created_at, updated_at FROM error_logs",        # contain CREATE / UPDATE as substrings
    "SELECT * FROM error_logs WHERE error_message LIKE '%update%'",
    "SELECT 'executive' AS title",
    "SELECT \"update\" FROM t",
    "SELECT lo_balance FROM t",                               # column, not the lo_* function family
    "WITH x AS (SELECT 1) SELECT * FROM x",
    "SELECT 1 /* ; DROP TABLE x */ -- trailing",
])
def test_allows_legitimate_queries(query):
    assert check(query) == (True, None)


@pytest.mark.parametrize("query", [
    "",
    "DROP TABLE employee",
    "SELECT 1; DROP TABLE employee",
    "SELECT * INTO copy FROM employee",
    "SELECT * FROM employee FOR UPDATE",
    "WITH x AS (DELETE FROM employee RETURNING *) SELECT * FROM x",
    "SELECT pg_sleep(8)",
    "SELECT PG_SLEEP (8)",
    "SELECT pg_read_file('/etc/passwd')",
    "SELECT pg_ls_dir('/')",
    "SELECT lo_import('/etc/hosts')",
    "SELECT set_config('lock_timeout', '0', false)",
    "SELECT nextval('employee_id_seq')",
    "SELECT dblink('host=evil', 'select 1')",
])
def test_blocks_dangerous_queries(query):
    ok, problem = check(query)
    assert not ok and problem
