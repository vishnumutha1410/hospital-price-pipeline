-- Read-only access for the Streamlit dashboard. Run once as ACCOUNTADMIN.
-- The app gets its own warehouse and budget, and can only read the marts.
use role accountadmin;

create warehouse if not exists hpp_app_wh
  warehouse_size = 'XSMALL' auto_suspend = 60 auto_resume = true initially_suspended = true;

create resource monitor if not exists hpp_app_monitor with credit_quota = 5
  triggers on 80 percent do notify on 100 percent do suspend;
alter warehouse hpp_app_wh set resource_monitor = hpp_app_monitor;

create role if not exists hpp_app_role;
grant usage on warehouse hpp_app_wh to role hpp_app_role;
grant usage on database hpp to role hpp_app_role;
grant usage on schema hpp.marts to role hpp_app_role;
grant select on all tables in schema hpp.marts to role hpp_app_role;
-- dbt also grants select on every marts table it builds (see dbt_project.yml)

create user if not exists app_svc
  type = service
  default_role = hpp_app_role
  default_warehouse = hpp_app_wh
  default_namespace = hpp.marts
  rsa_public_key = '<public key, the MIIB... line>';
grant role hpp_app_role to user app_svc;
