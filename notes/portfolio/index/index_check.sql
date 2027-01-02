-- 코스피 상위 200 비중상한 15% 지수를 SQL로 처음부터 다시 계산한다 (2014-03-31 = 1,000).
-- 입력: daily(하루에 종목마다 한 줄), excluded(빼는 리츠·인프라 회사의 종목 코드)

-- 1. 거래일 달력: 거래일마다 순서 번호를 붙인다.
CREATE TABLE calendar AS
SELECT date, ROW_NUMBER() OVER (ORDER BY date) AS day_no
FROM (SELECT DISTINCT date FROM daily);

-- 2. 정기 변경일(분기 마지막 거래일)과 선정일(5거래일 앞). 끝나지 않은 마지막 분기는 뺀다.
CREATE TABLE resets AS
WITH quarter_ends AS (
    SELECT MAX(date) AS reset_day
    FROM calendar
    GROUP BY SUBSTR(date, 1, 4), (CAST(SUBSTR(date, 6, 2) AS INTEGER) - 1) / 3
)
SELECT ROW_NUMBER() OVER (ORDER BY q.reset_day) AS reset_no, q.reset_day, s.date AS selection_day,
       COALESCE(LEAD(q.reset_day) OVER (ORDER BY q.reset_day), (SELECT MAX(date) FROM calendar)) AS until_day
FROM quarter_ends AS q
JOIN calendar AS c ON c.date = q.reset_day
JOIN calendar AS s ON s.day_no = c.day_no - 5
WHERE q.reset_day < (SELECT MAX(date) FROM calendar);

-- 3. 자료 점검: 모두 0이어야 한다. 0이 아니면 계산하기 전에 원인을 찾는다.
CREATE TABLE data_check AS
SELECT '같은 날 같은 종목이 두 줄' AS item, COUNT(*) AS found
FROM (SELECT 1 FROM daily GROUP BY date, stock_code HAVING COUNT(*) > 1)
UNION ALL
SELECT '선정일에 거래됐는데 시가총액이 없음', COUNT(*)
FROM daily
WHERE date IN (SELECT selection_day FROM resets) AND market = 'KOSPI' AND volume > 0 AND market_cap IS NULL
UNION ALL
SELECT '가격이 0 이하', COUNT(*) FROM daily WHERE total_return_close <= 0;

-- 4. 선정일 순위: 코스피 보통주 가운데 그날 거래된 종목. 상장 80일이 안 됐으면 빼되 시가총액 50위 안은 남긴다.
--    시가총액이 같으면 종목코드 순이다(자료에 시가총액이 같은 종목이 있는 날이 있다).
CREATE TABLE ranked AS
WITH traded AS (
    SELECT r.reset_no, r.reset_day, r.selection_day, d.stock_code, d.name, d.market_cap,
           ROW_NUMBER() OVER (PARTITION BY r.reset_no ORDER BY d.market_cap DESC, d.stock_code) AS rank_all
    FROM resets AS r
    JOIN daily AS d ON d.date = r.selection_day
    WHERE d.market = 'KOSPI' AND d.common_share = 1 AND d.volume > 0
), listed AS (
    SELECT stock_code, MIN(date) AS first_day FROM daily GROUP BY stock_code
)
SELECT t.reset_no, t.reset_day, t.stock_code, t.name, t.market_cap,
       ROW_NUMBER() OVER (PARTITION BY t.reset_no ORDER BY t.market_cap DESC, t.stock_code) AS size_rank
FROM traded AS t
JOIN listed AS l ON l.stock_code = t.stock_code
WHERE t.rank_all <= 50 OR JULIANDAY(t.selection_day) - JULIANDAY(l.first_day) >= 80;
CREATE INDEX ranked_by_stock ON ranked (stock_code, reset_no);

-- 5. 완충: 180위 안에 든 뒤 220위 밖으로 나간 적이 없으면 kept = 1.
--    (180위 안이거나 220위 밖이었던 가장 최근 선정일을 찾아, 그때 180위 안이었는지 본다.)
CREATE TABLE buffered AS
SELECT r.*,
       COALESCE((SELECT p.size_rank <= 180
                 FROM ranked AS p
                 WHERE p.stock_code = r.stock_code AND p.reset_no <= r.reset_no
                   AND (p.size_rank <= 180 OR p.size_rank > 220)
                 ORDER BY p.reset_no DESC LIMIT 1), 0) AS kept
FROM ranked AS r;

-- 6. 구성종목: kept인 종목부터, 모자라면 순위대로 200개.
--    리츠·인프라 회사와 정기 변경일 전에 상장폐지된 종목은 뺀다.
CREATE TABLE members AS
SELECT * FROM (
    SELECT b.*, ROW_NUMBER() OVER (PARTITION BY b.reset_no ORDER BY b.kept DESC, b.size_rank) AS pick_no
    FROM buffered AS b
    JOIN daily AS d ON d.stock_code = b.stock_code AND d.date = b.reset_day AND d.market_cap IS NOT NULL
    WHERE b.stock_code NOT IN (SELECT stock_code FROM excluded)
)
WHERE pick_no <= 200;

-- 7. 15% 상한: 큰 종목부터 본다. 앞 종목들이 모두 15%씩 가져갔다고 치고 남은 비중을 시가총액대로 나눴을 때
--    내 몫이 15%를 넘으면 나도 15%에서 멈춘다.
CREATE TABLE weights AS
WITH running AS (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY reset_no ORDER BY size_rank) AS place,
           SUM(market_cap) OVER (PARTITION BY reset_no ORDER BY size_rank DESC) AS cap_from_here  -- 나와 나보다 작은 종목의 합
    FROM members
), capped AS (
    SELECT *, market_cap / cap_from_here * (1 - (place - 1) * 0.15) > 0.15 AS is_capped
    FROM running
), rest AS (
    SELECT reset_no, SUM(is_capped) AS capped_count,
           SUM(CASE WHEN is_capped THEN 0 ELSE market_cap END) AS rest_cap
    FROM capped
    GROUP BY reset_no
)
SELECT c.reset_no, c.reset_day, c.stock_code, c.name, c.size_rank, c.is_capped,
       CASE WHEN c.is_capped THEN 0.15
            ELSE c.market_cap / r.rest_cap * (1 - r.capped_count * 0.15) END AS weight
FROM capped AS c
JOIN rest AS r ON r.reset_no = c.reset_no;

-- 8. 분기 안의 움직임: 정기 변경일 종가에 비중대로 담고 다음 정기 변경일까지 그대로 둔다.
--    가격이 없는 날(상장폐지 등)은 마지막 가격을 쓴다.
CREATE TABLE inside_quarter AS
WITH grid AS (
    SELECT r.reset_no, c.date, w.weight, s.total_return_close AS start_price,
           (SELECT d.total_return_close FROM daily AS d
            WHERE d.stock_code = w.stock_code AND d.date <= c.date AND d.total_return_close IS NOT NULL
            ORDER BY d.date DESC LIMIT 1) AS price
    FROM resets AS r
    JOIN calendar AS c ON c.date > r.reset_day AND c.date <= r.until_day
    JOIN weights AS w ON w.reset_no = r.reset_no
    JOIN daily AS s ON s.stock_code = w.stock_code AND s.date = r.reset_day
)
SELECT reset_no, date, SUM(weight * price / start_price) AS growth
FROM grid
GROUP BY reset_no, date;

-- 9. 분기마다 이어 붙인다. 분기의 시작값은 앞 분기의 마지막 지수다.
CREATE TABLE index_level AS
WITH RECURSIVE chain AS (
    SELECT 1 AS reset_no, 1000.0 AS start_level
    UNION ALL
    SELECT c.reset_no + 1, c.start_level * g.growth
    FROM chain AS c
    JOIN resets AS r ON r.reset_no = c.reset_no
    JOIN inside_quarter AS g ON g.reset_no = c.reset_no AND g.date = r.until_day
    WHERE c.reset_no < (SELECT MAX(reset_no) FROM resets)
)
SELECT g.date, c.start_level * g.growth AS level
FROM inside_quarter AS g
JOIN chain AS c ON c.reset_no = g.reset_no
ORDER BY g.date;
