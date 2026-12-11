# Furnishing file layout (this project's own)

The field set and the code values follow public descriptions of the Metro 2® base segment. The byte positions below are this project's own. The official Credit Reporting Resource Guide layout is licensed by the CDIA and is not reproduced here. The file is ASCII with one record per line, and every line is 283 bytes.

| Record | Content |
|---|---|
| Header | `HEADER` + furnisher id (10) + activity date `YYYYMMDD`, space-padded to 283 |
| Base | one per reportable account, fields below |
| Trailer | `TRAILER` + record count (9) + total current balance (15), space-padded to 283 |

Field types:

- `A`: text, left-justified, space-padded.
- `N`: whole dollars, right-justified, zero-filled, rounded half-up.
- `D`: `YYYYMMDD`, or zeros when empty.

| # | field | from | to | len | type | notes |
|---|---|---|---|---|---|---|
| 1 | `record_type` | 1 | 1 | 1 | A | `B` = base segment |
| 2 | `activity_date` | 2 | 9 | 8 | D | month end the record describes |
| 3 | `account_number` | 10 | 29 | 20 | A | `LN` + 10-digit loan id |
| 4 | `portfolio_type` | 30 | 30 | 1 | A | `I` installment, `R` revolving |
| 5 | `account_type` | 31 | 32 | 2 | A | `01` unsecured installment, `00` auto, `18` credit card |
| 6 | `date_opened` | 33 | 40 | 8 | D |  |
| 7 | `credit_limit` | 41 | 49 | 9 | N | revolving only; whole dollars |
| 8 | `original_amount` | 50 | 58 | 9 | N | highest credit / original loan amount |
| 9 | `terms_duration` | 59 | 61 | 3 | A | months, or `REV` |
| 10 | `scheduled_payment` | 62 | 70 | 9 | N | 0 once paid or charged off |
| 11 | `actual_payment` | 71 | 79 | 9 | N | sum of payments posted in the month |
| 12 | `account_status` | 80 | 81 | 2 | A | 11 current; 71/78/80/82/83/84 = 30/60/90/120/150/180+ days; 97 charged off; 13 paid/closed |
| 13 | `payment_history` | 82 | 105 | 24 | A | previous 24 months, most recent first: 0 current, 1–6 = 30–180 days, L charged off, B no history |
| 14 | `special_comment` | 106 | 107 | 2 | A | `CP` = account in a forbearance plan (this layout's code) |
| 15 | `compliance_condition` | 108 | 109 | 2 | A | `XB` dispute under investigation; `XH` dispute resolved this month |
| 16 | `current_balance` | 110 | 118 | 9 | N |  |
| 17 | `amount_past_due` | 119 | 127 | 9 | N |  |
| 18 | `original_chargeoff` | 128 | 136 | 9 | N |  |
| 19 | `date_first_delinquency` | 137 | 144 | 8 | D | DOFD: starts the 7-year clock |
| 20 | `date_closed` | 145 | 152 | 8 | D |  |
| 21 | `date_last_payment` | 153 | 160 | 8 | D |  |
| 22 | `ecoa` | 161 | 161 | 1 | A | `1` individual |
| 23 | `consumer_info_indicator` | 162 | 162 | 1 | A | `A` chapter 7 petition, `D` chapter 13 petition |
| 24 | `surname` | 163 | 187 | 25 | A |  |
| 25 | `first_name` | 188 | 207 | 20 | A |  |
| 26 | `ssn` | 208 | 216 | 9 | A |  |
| 27 | `dob` | 217 | 224 | 8 | D |  |
| 28 | `address` | 225 | 256 | 32 | A |  |
| 29 | `city` | 257 | 276 | 20 | A |  |
| 30 | `state` | 277 | 278 | 2 | A |  |
| 31 | `zip` | 279 | 283 | 5 | A |  |

An account stops being reported in the month after it is first reported with status 13. Charged-off accounts keep being reported with status 97 for as long as they carry a balance.
