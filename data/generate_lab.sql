-- data/generate_lab.sql
-- Generate synthetic data for testing flashquery.

DROP TABLE IF EXISTS orders CASCADE;
DROP TABLE IF EXISTS customers CASCADE;

CREATE TABLE customers (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT,
    country TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

INSERT INTO customers (name, email, country, created_at)
SELECT
    'Customer_' || g,
    'customer_' || g || '@example.com',
    (ARRAY['Nigeria', 'USA', 'UK', 'Kenya', 'India', 'Canada', 'Germany'])[floor(random() * 7) + 1],
    NOW() - (random() * INTERVAL '730 days')
FROM generate_series(1, 10000) AS g;

CREATE TABLE orders (
    id SERIAL PRIMARY KEY,
    customer_id INTEGER NOT NULL REFERENCES customers(id),
    total DECIMAL(10,2) NOT NULL,
    status TEXT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

-- Note: (random() * 9999)::int + 1 gives [1, 10000], matching the customers table.
INSERT INTO orders (customer_id, total, status, created_at)
SELECT
    (random() * 9999)::int + 1,
    round((random() * 500 + 5)::numeric, 2),
    (ARRAY['pending', 'completed', 'cancelled'])[floor(random() * 3) + 1],
    NOW() - (random() * INTERVAL '365 days')
FROM generate_series(1, 100000);

-- Deliberately NO index on customer_id — we want a slow query to optimize.
CREATE INDEX idx_orders_created_at ON orders(created_at);
CREATE INDEX idx_orders_status ON orders(status);

ANALYZE customers;
ANALYZE orders;

-- Loud failure if data is missing.
DO $$
DECLARE
    c_count INTEGER;
    o_count INTEGER;
BEGIN
    SELECT COUNT(*) INTO c_count FROM customers;
    SELECT COUNT(*) INTO o_count FROM orders;

    RAISE NOTICE 'customers: %', c_count;
    RAISE NOTICE 'orders:    %', o_count;

    IF c_count <> 10000 THEN
        RAISE EXCEPTION 'Expected 10000 customers, got %', c_count;
    END IF;
    IF o_count <> 100000 THEN
        RAISE EXCEPTION 'Expected 100000 orders, got %', o_count;
    END IF;
END $$;




























-- -- data/generate_lab.sql
-- -- Generate synthetic data for testing flashquery

-- -- Drop existing tables (if they exist)
-- DROP TABLE IF EXISTS orders CASCADE;
-- DROP TABLE IF EXISTS customers CASCADE;

-- -- Create customers table
-- CREATE TABLE customers (
--     id SERIAL PRIMARY KEY,
--     name TEXT NOT NULL,
--     email TEXT,
--     country TEXT NOT NULL,
--     created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
-- );

-- -- Insert 10,000 customers
-- INSERT INTO customers (name, email, country, created_at)
-- SELECT 
--     'Customer_' || g,
--     'customer_' || g || '@example.com',
--     (ARRAY['Nigeria', 'USA', 'UK', 'Kenya', 'India', 'Canada', 'Germany'])[floor(random() * 7) + 1],
--     NOW() - (random() * INTERVAL '730 days')
-- FROM generate_series(1, 10000) AS g;

-- -- Create orders table
-- CREATE TABLE orders (
--     id SERIAL PRIMARY KEY,
--     customer_id INTEGER NOT NULL REFERENCES customers(id),
--     total DECIMAL(10,2) NOT NULL,
--     status TEXT NOT NULL,
--     created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
-- );

-- -- Insert 100,000 orders
-- INSERT INTO orders (customer_id, total, status, created_at)
-- SELECT
--     (random() * 10000)::int + 1,
--     round((random() * 500 + 5)::numeric, 2),
--     (ARRAY['pending', 'completed', 'cancelled'])[floor(random() * 3) + 1],
--     NOW() - (random() * INTERVAL '365 days')
-- FROM generate_series(1, 100000);

-- -- Create indexes for performance testing
-- CREATE INDEX idx_orders_customer_id ON orders(customer_id);
-- CREATE INDEX idx_orders_created_at ON orders(created_at);
-- CREATE INDEX idx_orders_status ON orders(status);

-- -- Analyze tables for fresh statistics
-- ANALYZE customers;
-- ANALYZE orders;

-- -- Show counts
-- SELECT 'customers' AS table_name, COUNT(*) AS row_count FROM customers
-- UNION ALL
-- SELECT 'orders', COUNT(*) FROM orders;