CREATE TABLE IF NOT EXISTS dc_voltage (
    device_id text NOT NULL,
    sample_id text NOT NULL,
    sampled_at timestamptz NOT NULL,
    voltage_v double precision NOT NULL CHECK (voltage_v BETWEEN 0 AND 36),
    source text NOT NULL CHECK (source = 'bench_dc'),
    received_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (device_id, sample_id)
);

CREATE INDEX IF NOT EXISTS dc_voltage_latest
    ON dc_voltage (device_id, sampled_at DESC, received_at DESC, sample_id DESC);
