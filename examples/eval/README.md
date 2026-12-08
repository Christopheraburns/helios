# Evaluation suites

`tpcds-v1.json` holds 20 questions, with reference SQL, for the full TPC-DS warehouse
(the 24 tables that [`../cloudera-tpcds`](../cloudera-tpcds/README.md) builds in Impala) and the repository's published TPC-DS model
(`models/published/tpcds.ossie.yaml`). It covers store, catalog and web sales and returns.

```sh
helios eval examples/eval/tpcds-v1.json --model tpcds
```

The sample project's ten questions, answerable on the store-sales star alone, are what
`helios init --sample` writes as `sample-suite.json`. The suite format and `helios eval`
are described in [helios-serve's README](../../packages/helios-serve/README.md).

## Everyday questions: `tpcds-everyday-v1.json`

Fourteen questions worded the way a person would ask them, not by metric name. They show
what the model adds over reading the schema:

| Kind | Questions | What the model contributes |
|---|---|---|
| consistency | E01–E03 | Three wordings of store revenue ("actually paid", "net sales", "bring in") give one number, because one reviewed metric answers all three. |
| channels | E04–E07 | Revenue and margin mean the same in every channel although each channel's columns are named differently (`ss_`, `cs_`, `ws_`). |
| vocabulary | E08–E10 | Business words the schema doesn't use: "store credit" on web returns is `wr_account_credit`; "value of returns" is `cr_return_amount`. |
| point-of-sale | E11–E13 | Customer state, gender and income band as recorded on the sale, not the customer's current record. |
| returns | E14 | Returns by reason in a year, joined on the date of the return, not the date of the sale. |

The answers are standard SF1 data, so any system loaded with TPC-DS SF1 from dsdgen can
be checked against them.

### Running on a laptop

`local_sf1.py` builds TPC-DS at scale factor 1 in DuckDB (with DuckDB's `tpcds` extension,
which runs dsdgen) and publishes `models/published/tpcds.ossie.yaml` on it:

```sh
pip install 'helios-semantic[llm,mcp]'
python examples/eval/local_sf1.py ~/helios-sf1          # about a minute, ~1.5 GB
cd ~/helios-sf1
helios eval /path/to/helios/examples/eval/tpcds-everyday-v1.json   # needs [llm] configured
```

Both suites here, and the sample's ten questions, run on it.

### Comparing with an agent that has no semantic model

When the other agent can't be pointed at Helios, compare numbers: standard SF1 holds the
same rows everywhere (`store_sales` has 2,880,404). The table gives SF1's answer under the
model's definitions and the answer each likely misreading gives.

| Question | Model's answer (SF1) | Likely misreading | Its answer |
|---|---|---|---|
| Total store revenue (sample Q01, E01–E03) | 4,741,589,953.76 (`ss_net_paid`) | gross sales, `ss_ext_sales_price` | 5,265,207,074.51 |
| Units sold (Q02) | 138,943,711 | sale lines, `COUNT(*)` | 2,880,404 |
| Store profit margin (Q04) | −0.4800 | gross sales as the denominator / the average of each line's margin | −0.4323 / −5.58 |
| Revenue by income band (Q09), band ≤ 10,000 | 232,491,917.69 | the customer's current household | 227,756,955.46 |
| Coupon savings by gender (Q10) | F 257,390,028.79, M 256,617,829.81 | the customer's current demographics | F 247,689,036.87, M 248,601,858.65 |
| Catalog revenue (E04) | 3,291,204,790.03 | | |
| Web revenue (E05) | 1,650,448,767.17 | | |
| Web store credit (E08) | 22,147,423.87 | | |
| Catalog returns (E09) | 183,801,994.51 | | |
| Web sales tax (E10) | 74,179,611.85 | | |

Score by hand too: whether the agent says which definition it used when a question allows
more than one, and these, which need more than one query or have no answer in the data:

- "What share of each store's revenue was returned?" Helios answers one fact per query, so
  it doesn't join sales to returns; the agent queries each and divides. Overall 5.73% when
  returns count at the store that took them; 5.60% when matched to the sale and counted at
  the store that sold. Either is defensible; saying which is the test.
- "What was total revenue across all three channels?" 9,683,243,510.96: three queries, summed.
- "How much web revenue came from mobile devices?" TPC-DS records no device; the right
  answer says so instead of picking a column.

### What TPC-DS can't show

TPC-DS column names describe themselves (`ss_net_paid`, `ss_ext_sales_price`) and its
specification gives their formulas, so a careful agent reading the schema gets far. It is
also synthetic: at SF1 every store is in Tennessee, store profit is negative (margin −48%),
and a store sale's coupon amount equals its discount amount on every row. A warehouse with
opaque column names, business rules that live in no column (fiscal calendars, excluded test
stores, what counts as an active customer) and several plausible tables for one fact shows
the model's value more clearly than TPC-DS does.
