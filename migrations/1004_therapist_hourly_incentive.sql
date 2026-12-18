-- Per-hour incentive: a fixed amount for every completed hour in the month, optionally only once the therapist has
-- completed a minimum number of appointments and/or hours that month (0 = no minimum). Added on top of the percentage incentive.
ALTER TABLE therapists ADD COLUMN hourly_rate NUMERIC(10,2) NOT NULL DEFAULT 0 CHECK (hourly_rate >= 0);
ALTER TABLE therapists ADD COLUMN hourly_min_appointments INTEGER NOT NULL DEFAULT 0 CHECK (hourly_min_appointments >= 0);
COMMENT ON COLUMN therapists.hourly_rate IS 'Incentive paid for each completed hour of service in a month (e.g. 30 per hour: 350 hours = 10,500); 0 = no hourly incentive.';
COMMENT ON COLUMN therapists.hourly_min_appointments IS 'Completed appointments needed in the month before the hourly incentive is earned; 0 = no minimum, every completed hour always earns it.';
ALTER TABLE therapists ADD COLUMN hourly_min_hours NUMERIC(7,2) NOT NULL DEFAULT 0 CHECK (hourly_min_hours >= 0);
COMMENT ON COLUMN therapists.hourly_min_hours IS 'Completed hours needed in the month before the hourly incentive is earned; 0 = no minimum hours.';
