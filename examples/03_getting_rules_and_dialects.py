"""This is an example of how get basic options from sqlfluff."""

import sqlfluff

#  -------- DIALECTS ----------

dialects = sqlfluff.list_dialects()
# dialects = [DialectTuple(label='ansi', name='ansi', inherits_from='nothing'), ...]
dialect_names = [dialect.label for dialect in dialects]
# dialect_names = ["ansi", "snowflake", ...]


#  -------- RULES ----------

rules = sqlfluff.list_rules()
# rules = [
#     RuleTuple(
#         code='Example_LT01',
#         description='ORDER BY on these columns is forbidden!'
#     ),
#     ...
# ]
rule_codes = [rule.code for rule in rules]
# rule_codes = ["LT01", "LT02", ...]

#  -------- LINT PROVENANCE ----------

# If you need to know how a run was configured, `explain()` reports the
# dialect which was used and the rules which ran, including why each rule was
# included or excluded and where each rule parameter came from.
report = sqlfluff.explain(
    "SELECT 1",
    dialect="ansi",
    rules=["references"],
    exclude_rules=["RF02"],
)
# report["dialect"] = {"name": "ansi", "source": {...}}
# report["rules"] = ["RF01", "RF03", ...]
# report["rulepack"]["selections"]["RF05"]["included_by"] = [
#     {"reference": "references", "codes": [...], "source": {...}}
# ]
