BEGIN;

DO $$
DECLARE
    sample_concert_id bigint;
    sample_performance_id bigint;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('open-rush-kind-dev-seed'));

    SELECT id INTO sample_concert_id FROM concerts
    WHERE title = 'Open Rush 로컬 데모' ORDER BY id LIMIT 1;

    IF sample_concert_id IS NULL THEN
        INSERT INTO concerts (title, description, max_tickets_per_user)
        VALUES ('Open Rush 로컬 데모', '로컬 예매 확인용 공연', 4)
        RETURNING id INTO sample_concert_id;
    END IF;

    SELECT id INTO sample_performance_id FROM performances
    WHERE concert_id = sample_concert_id AND venue = '로컬 데모 공연장'
        AND booking_closes_at > now()
    ORDER BY id LIMIT 1;

    IF sample_performance_id IS NULL THEN
        INSERT INTO performances (concert_id, venue, starts_at, booking_opens_at, booking_closes_at)
        VALUES (sample_concert_id, '로컬 데모 공연장', now() + interval '31 days',
                now() - interval '1 day', now() + interval '30 days')
        RETURNING id INTO sample_performance_id;
    END IF;

    INSERT INTO performance_seats (performance_id, seat_number, price, status)
    SELECT sample_performance_id, 'A-' || seat, 15000, 'AVAILABLE'
    FROM generate_series(1, 8) AS seats(seat)
    ON CONFLICT (performance_id, seat_number) DO NOTHING;
END $$;

COMMIT;

SELECT performance.id AS performance_id, seat.id AS seat_id, seat.seat_number, seat.status
FROM concerts concert
JOIN performances performance ON performance.concert_id = concert.id
JOIN performance_seats seat ON seat.performance_id = performance.id
WHERE concert.title = 'Open Rush 로컬 데모' AND performance.venue = '로컬 데모 공연장'
    AND now() BETWEEN performance.booking_opens_at AND performance.booking_closes_at
ORDER BY performance.id, seat.id;
