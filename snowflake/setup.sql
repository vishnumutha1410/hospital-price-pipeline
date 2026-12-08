-- One-time Snowflake setup, run by hand in a worksheet as ACCOUNTADMIN.
-- Order: 1 compute and storage, 2 S3 connection, 3 load, 4 the dbt user.

------------------------------------------------------------------
-- 1. Compute, database, role, budget
------------------------------------------------------------------
use role accountadmin;

create warehouse if not exists hpp_wh
  warehouse_size = 'XSMALL' auto_suspend = 60 auto_resume = true initially_suspended = true;

create database if not exists hpp;
create schema if not exists hpp.raw;       -- as loaded from S3
create schema if not exists hpp.staging;   -- dbt views
create schema if not exists hpp.marts;     -- dbt tables

create role if not exists hpp_role;
grant usage on warehouse hpp_wh to role hpp_role;
grant all on database hpp to role hpp_role;
grant all on all schemas in database hpp to role hpp_role;
grant all on future schemas in database hpp to role hpp_role;
set stmt = 'grant role hpp_role to user "' || current_user() || '"';
execute immediate $stmt;

create resource monitor if not exists hpp_monitor with credit_quota = 20
  triggers on 80 percent do notify on 100 percent do suspend;
alter warehouse hpp_wh set resource_monitor = hpp_monitor;

------------------------------------------------------------------
-- 2. S3 connection without keys: Snowflake assumes a read-only AWS role
--    (AWS side: policy snowflake-hpp-read on curated/ and reference/,
--     role snowflake-hpp-role trusting the user and external id from DESC INTEGRATION)
------------------------------------------------------------------
create storage integration if not exists s3_hpp
  type = external_stage
  storage_provider = 'S3'
  enabled = true
  storage_aws_role_arn = 'arn:aws:iam::<aws-account-id>:role/snowflake-hpp-role'
  storage_allowed_locations = ('s3://vishnu-hospital-prices-2026/curated/',
                               's3://vishnu-hospital-prices-2026/reference/');
desc integration s3_hpp;    -- STORAGE_AWS_IAM_USER_ARN and STORAGE_AWS_EXTERNAL_ID go in the role's trust policy

grant usage on integration s3_hpp to role hpp_role;

use role hpp_role;
use warehouse hpp_wh;
use schema hpp.raw;

create or replace file format parquet_fmt type = parquet;
create or replace file format csv_fmt type = csv parse_header = true field_optionally_enclosed_by = '"';

create or replace stage prices_stage
  url = 's3://vishnu-hospital-prices-2026/curated/prices/'
  storage_integration = s3_hpp
  file_format = parquet_fmt;
create or replace stage reference_stage
  url = 's3://vishnu-hospital-prices-2026/reference/'
  storage_integration = s3_hpp;

------------------------------------------------------------------
-- 3. Load (MEDIUM for the load only, then back to XSMALL)
------------------------------------------------------------------
alter warehouse hpp_wh set warehouse_size = 'MEDIUM';

create or replace table prices using template (
  select array_agg(object_construct(*)) within group (order by order_id)
  from table(infer_schema(location => '@prices_stage', file_format => 'parquet_fmt', ignore_case => true)));
copy into prices from @prices_stage
  file_format = (format_name = 'parquet_fmt') match_by_column_name = case_insensitive;

create or replace table payer_map using template (
  select array_agg(object_construct(*)) within group (order by order_id)
  from table(infer_schema(location => '@reference_stage/payers/payer_map.csv',
                          file_format => 'csv_fmt', ignore_case => true)));
copy into payer_map from @reference_stage/payers/payer_map.csv
  file_format = (format_name = 'csv_fmt') match_by_column_name = case_insensitive;

alter warehouse hpp_wh set warehouse_size = 'XSMALL';

------------------------------------------------------------------
-- 4. dbt service user: key pair only, no password
------------------------------------------------------------------
use role accountadmin;
create user if not exists dbt_svc
  type = service
  default_role = hpp_role
  default_warehouse = hpp_wh
  default_namespace = hpp.staging
  rsa_public_key = '<public key, the MIIB... line>';
grant role hpp_role to user dbt_svc;
