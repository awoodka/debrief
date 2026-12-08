-- Jobs state: the fewest years of experience the scoring call read as required. Code compares them
-- with filters.max_years (rank.verdict). 0: none required. Null: an answer from before the call
-- reported years, which the description's years stand in for.
ALTER TABLE scores ADD COLUMN years_required INTEGER;
