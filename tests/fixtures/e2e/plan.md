# Plan: calc helpers

## Task 1: Addition

- **Goal:** add two numbers, rejecting anything that is not a number
- **Spec:** [arith#AR1]
- **Files:** `calc/add.py`, `tests/test_add.py`
- **Tests:** add(2, 3) == 5; add("2", 3) raises TypeError
- **Acceptance:**
  ```
  python3 -m unittest discover -s tests -p test_add.py
  python3 -m unittest discover -s tests
  ```
- **Tier:** standard (small behaviour with one error case)
- **Depends:** none

## Task 2: Multiplication

- **Goal:** multiply two numbers
- **Spec:** [arith#AR2]
- **Files:** `calc/mul.py`, `tests/test_mul.py`
- **Tests:** mul(2, 3) == 6; mul(1.5, 2) == 3.0
- **Acceptance:**
  ```
  python3 -m unittest discover -s tests -p test_mul.py
  python3 -m unittest discover -s tests
  ```
- **Tier:** standard (small behaviour)
- **Depends:** none

## Task 3: Mean

- **Goal:** the mean of a list of numbers, summed with add
- **Spec:** [arith#AR3]
- **Files:** `calc/stats.py`, `tests/test_stats.py`
- **Tests:** mean([1, 2, 3]) == 2
- **Acceptance:**
  ```
  python3 -m unittest discover -s tests -p test_stats.py
  python3 -m unittest discover -s tests
  ```
- **Tier:** standard (uses task 1's add)
- **Depends:** 1

## Task 4: Report line

- **Goal:** the one-line product report, computed with mul
- **Spec:** [report#RP1]
- **Files:** `calc/report.py`, `tests/test_report.py`
- **Tests:** report(2, 3) == "2 x 3 = 6"
- **Acceptance:**
  ```
  python3 -m unittest discover -s tests -p test_report.py
  python3 -m unittest discover -s tests
  ```
- **Tier:** standard (uses task 2's mul)
- **Depends:** 2

## Decisions made while planning

- **Lanes:** tasks 1 and 2 are independent and run in parallel; 3 and 4 each wait for one of them.
