"""Private ops dashboard (Day 5): ops.sriomkar.com.

Separate service/container from the public jobs dashboard. DB
access is ONLY via get_ops_dashboard_pool (ops_dashboard_user);
never import the shared write pool or the public reader pool.
"""
