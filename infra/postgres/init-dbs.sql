CREATE ROLE keycloak WITH LOGIN PASSWORD 'keycloak_dev_password';
CREATE DATABASE keycloak OWNER keycloak;
GRANT ALL PRIVILEGES ON DATABASE keycloak TO keycloak;