-- 가치 지수의 종목 선정을 SQL로 다시 계산한다. index_check.sql의 1~6절(달력, 정기 변경일, 순위, 200종목) 다음,
-- 7~9절(15% 상한, 지수 계산) 앞에 넣는다. 7~9절은 그대로 쓰므로 members를 가치 구성종목으로 바꾸고
-- 정기 변경 번호를 기준일(2016-06-30)부터 다시 매긴다.
-- 추가 입력: quarterly(공시별 분기 재무), company_cap(날짜·종목별 회사 유통 시가총액)

-- V1. 선정일에 쓸 수 있던 마지막 분기 공시. 결산일이 가장 늦은 것, 같으면 늦게 나온 정정을 쓴다.
CREATE TABLE fund_on_selection AS
SELECT reset_no, stock_code, owners_equity, ttm_owners_net_income FROM (
    SELECT r.reset_no, k.stock_code, q.owners_equity, q.ttm_owners_net_income,
           ROW_NUMBER() OVER (PARTITION BY r.reset_no, k.stock_code
                              ORDER BY q.period_end DESC, q.available_from DESC, q.rcept_no DESC) AS latest
    FROM resets AS r
    JOIN ranked AS k ON k.reset_no = r.reset_no
    JOIN quarterly AS q ON q.stock_code = k.stock_code AND q.available_from <= r.selection_day AND q.used_in_cache = 1
)
WHERE latest = 1;

-- V2. 지표를 잴 종목: 순위가 매겨진 코스피 보통주(상장 기간 조건 통과) 가운데 금융사가 아니고 지배주주 자본이 0보다 큰 종목.
CREATE TABLE usable AS
SELECT k.reset_no, k.stock_code,
       f.owners_equity / c.company_cap AS bp,
       f.ttm_owners_net_income / c.company_cap AS ep
FROM ranked AS k
JOIN resets AS r ON r.reset_no = k.reset_no
JOIN daily AS d ON d.stock_code = k.stock_code AND d.date = r.selection_day
JOIN fund_on_selection AS f ON f.reset_no = k.reset_no AND f.stock_code = k.stock_code
LEFT JOIN company_cap AS c ON c.stock_code = k.stock_code AND c.date = r.selection_day
WHERE d.financial_sector = 0 AND f.owners_equity > 0;

-- V3. 백분위: (순위 - 1) / (종목 수 - 1), 0이 가장 낮고 1이 가장 높다. 값이 같으면 종목 코드 순서.
CREATE TABLE scores AS
WITH bp AS (
    SELECT reset_no, stock_code,
           (ROW_NUMBER() OVER (PARTITION BY reset_no ORDER BY bp, stock_code) - 1.0)
           / (COUNT(*) OVER (PARTITION BY reset_no) - 1.0) AS bp_pct
    FROM usable WHERE bp IS NOT NULL
), ep AS (
    SELECT reset_no, stock_code,
           (ROW_NUMBER() OVER (PARTITION BY reset_no ORDER BY ep, stock_code) - 1.0)
           / (COUNT(*) OVER (PARTITION BY reset_no) - 1.0) AS ep_pct
    FROM usable WHERE ep IS NOT NULL
)
SELECT b.reset_no, b.stock_code, b.bp_pct, e.ep_pct, (b.bp_pct + e.ep_pct) / 2 AS score
FROM bp AS b JOIN ep AS e ON e.reset_no = b.reset_no AND e.stock_code = b.stock_code;

-- V4. 200종목 가운데 점수가 있는 종목의 위 절반(n개면 위에서 (n + 1) / 2개, 소수점 아래 버림).
CREATE TABLE value_members AS
SELECT * FROM (
    SELECT m.*, s.score,
           ROW_NUMBER() OVER (PARTITION BY m.reset_no ORDER BY s.score DESC, m.stock_code) AS score_rank,
           COUNT(*) OVER (PARTITION BY m.reset_no) AS scored
    FROM members AS m
    JOIN scores AS s ON s.reset_no = m.reset_no AND s.stock_code = m.stock_code
)
WHERE score_rank <= (scored + 1) / 2;

-- V5. 기준일부터 정기 변경 번호를 다시 매기고, 7~9절이 읽는 members를 가치 구성종목으로 바꾼다.
CREATE TABLE value_offset AS
SELECT MIN(reset_no) - 1 AS shift FROM resets WHERE reset_day >= '2016-06-30';
DELETE FROM resets WHERE reset_day < '2016-06-30';
UPDATE resets SET reset_no = reset_no - (SELECT shift FROM value_offset);
DROP TABLE members;
CREATE TABLE members AS
SELECT reset_no - (SELECT shift FROM value_offset) AS reset_no, reset_day, stock_code, name, market_cap,
       size_rank, kept, pick_no, score, score_rank
FROM value_members
WHERE reset_day >= '2016-06-30';
