"""A data-platform testing layer: product events checked at the source, a bronze, silver and gold
pipeline, contracts that generate their own checks, a data diff, tiered promotion, PHI policy and
lineage.

DuckDB stands in for Databricks so everything runs on a laptop and in CI. See docs/data-platform.md.
"""
