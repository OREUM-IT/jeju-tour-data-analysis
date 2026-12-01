-- Least privilege for the collector role (created by apply-weather-collector.sh with a generated password).
revoke all on schema weather from public;
grant usage on schema weather to weather_collector;
grant select, insert, update, delete on weather.aws_minute, weather.collector_state, weather.radar_frame to weather_collector;
revoke create on schema public from weather_collector;
