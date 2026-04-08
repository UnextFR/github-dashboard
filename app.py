import streamlit as st
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import requests
from datetime import datetime, timedelta
from collections import Counter, defaultdict
import os
import json

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

st.set_page_config(page_title="ULearn - GitHub Dashboard", page_icon="📊", layout="wide")

REPO_OWNER = os.getenv("GITHUB_OWNER", "UnextFR")
REPO_NAME = os.getenv("GITHUB_REPO_NAME", "ULearn")
REPO_FULL = f"{REPO_OWNER}/{REPO_NAME}"
try:
    _secret_token = st.secrets["GITHUB_TOKEN"]
except (KeyError, FileNotFoundError):
    _secret_token = ""
TOKEN = os.getenv("GITHUB_TOKEN", "") or _secret_token

if not TOKEN:
    st.error("Set GITHUB_TOKEN in Streamlit secrets or env var.")
    st.stop()

HEADERS = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
GQL_URL = "https://api.github.com/graphql"
REST_URL = "https://api.github.com"

# ---------------------------------------------------------------------------
# GraphQL helpers
# ---------------------------------------------------------------------------

def gql(query, variables=None):
    import time as _time
    for attempt in range(3):
        resp = requests.post(GQL_URL, headers=HEADERS, json={"query": query, "variables": variables or {}})
        if resp.status_code == 502:
            _time.sleep(2 * (attempt + 1))
            continue
        break
    if resp.status_code != 200:
        st.error(f"GitHub API error {resp.status_code}: {resp.text[:500]}")
        st.stop()
    data = resp.json()
    if "errors" in data:
        st.error(f"GraphQL error: {data['errors']}")
        st.stop()
    return data["data"]


def paginate_gql(query_template, path_to_nodes, path_to_page_info, variables=None):
    """Generic pagination for GraphQL connections."""
    all_nodes = []
    cursor = None
    variables = variables or {}
    while True:
        variables["cursor"] = cursor
        data = gql(query_template, variables)
        # Navigate to nodes
        obj = data
        for key in path_to_nodes:
            obj = obj[key]
        all_nodes.extend(obj)
        # Navigate to pageInfo
        pi = data
        for key in path_to_page_info:
            pi = pi[key]
        if pi["hasNextPage"]:
            cursor = pi["endCursor"]
        else:
            break
    return all_nodes

# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

@st.cache_data(ttl=600, show_spinner=False)
def load_all():
    progress = st.empty()

    # --- Repo info --------------------------------------------------------
    progress.info("⚡ Loading repo info...")
    info_data = gql("""
    query($owner: String!, $name: String!) {
      repository(owner: $owner, name: $name) {
        stargazerCount
        forkCount
        createdAt
        primaryLanguage { name }
        diskUsage
        issues(states: OPEN) { totalCount }
      }
    }
    """, {"owner": REPO_OWNER, "name": REPO_NAME})
    r = info_data["repository"]
    repo_info = {
        "stars": r["stargazerCount"],
        "forks": r["forkCount"],
        "open_issues": r["issues"]["totalCount"],
        "created_at": datetime.fromisoformat(r["createdAt"].replace("Z", "+00:00")),
        "language": r["primaryLanguage"]["name"] if r["primaryLanguage"] else "N/A",
        "size_kb": r["diskUsage"],
    }

    # --- Commits ----------------------------------------------------------
    progress.info("⚡ Loading commits...")
    commit_nodes = paginate_gql(
        """
        query($owner: String!, $name: String!, $cursor: String) {
          repository(owner: $owner, name: $name) {
            defaultBranchRef {
              target {
                ... on Commit {
                  history(first: 100, after: $cursor) {
                    nodes {
                      oid
                      message
                      committedDate
                      author { user { login } name }
                    }
                    pageInfo { hasNextPage endCursor }
                  }
                }
              }
            }
          }
        }
        """,
        ["repository", "defaultBranchRef", "target", "history", "nodes"],
        ["repository", "defaultBranchRef", "target", "history", "pageInfo"],
        {"owner": REPO_OWNER, "name": REPO_NAME}
    )
    commits = []
    for c in commit_nodes:
        author = c["author"]["user"]["login"] if c["author"].get("user") else c["author"].get("name", "unknown")
        commits.append({
            "sha": c["oid"][:7],
            "date": c["committedDate"],
            "author": author,
            "message": c["message"].split("\n")[0][:80],
        })
    df_commits = pd.DataFrame(commits)
    if not df_commits.empty:
        df_commits["date"] = pd.to_datetime(df_commits["date"], utc=True)

    # --- Code churn + per-author lines (REST stats API - 1 call) ----------
    progress.info("⚡ Loading code stats...")
    df_churn = pd.DataFrame()
    df_author_lines = pd.DataFrame()
    try:
        import time
        # GitHub returns 202 on first call while computing stats - retry up to 10 times
        for attempt in range(10):
            resp = requests.get(f"{REST_URL}/repos/{REPO_FULL}/stats/contributors", headers=HEADERS)
            if resp.status_code == 200:
                break
            if resp.status_code == 202:
                progress.info(f"⚡ Loading code stats... (GitHub computing, attempt {attempt + 1}/10)")
                time.sleep(3)
                continue
            break
        if resp.status_code == 200 and resp.json():
            weekly_churn = defaultdict(lambda: {"additions": 0, "deletions": 0})
            author_totals = []
            for contributor in resp.json():
                author = contributor.get("author", {}).get("login", "unknown")
                total_a = sum(w["a"] for w in contributor.get("weeks", []))
                total_d = sum(w["d"] for w in contributor.get("weeks", []))
                author_totals.append({
                    "author": author,
                    "additions": total_a,
                    "deletions": total_d,
                    "net": total_a - total_d,
                })
                for week in contributor.get("weeks", []):
                    wk = datetime.utcfromtimestamp(week["w"]).isoformat()
                    weekly_churn[wk]["additions"] += week["a"]
                    weekly_churn[wk]["deletions"] += week["d"]
            df_churn = pd.DataFrame([
                {"date": k, "additions": v["additions"], "deletions": v["deletions"]}
                for k, v in weekly_churn.items()
            ])
            if not df_churn.empty:
                df_churn["date"] = pd.to_datetime(df_churn["date"], utc=True)
                df_churn = df_churn.sort_values("date")
            df_author_lines = pd.DataFrame(author_totals)
    except Exception:
        pass

    # --- Pull Requests ----------------------------------------------------
    progress.info("⚡ Loading pull requests...")
    pr_nodes = paginate_gql(
        """
        query($owner: String!, $name: String!, $cursor: String) {
          repository(owner: $owner, name: $name) {
            pullRequests(first: 30, after: $cursor, orderBy: {field: CREATED_AT, direction: DESC}) {
              nodes {
                number
                title
                state
                createdAt
                closedAt
                mergedAt
                additions
                deletions
                author { login }
                commits { totalCount }
                comments { totalCount }
                reviews { totalCount }
              }
              pageInfo { hasNextPage endCursor }
            }
          }
        }
        """,
        ["repository", "pullRequests", "nodes"],
        ["repository", "pullRequests", "pageInfo"],
        {"owner": REPO_OWNER, "name": REPO_NAME}
    )
    prs = []
    for pr in pr_nodes:
        created = pr["createdAt"]
        closed = pr["closedAt"]
        merged = pr["mergedAt"]
        time_to_close = None
        if closed and created:
            dt_created = datetime.fromisoformat(created.replace("Z", "+00:00"))
            dt_closed = datetime.fromisoformat(closed.replace("Z", "+00:00"))
            time_to_close = (dt_closed - dt_created).total_seconds() / 3600
        prs.append({
            "number": pr["number"],
            "title": pr["title"][:60],
            "author": pr["author"]["login"] if pr.get("author") else "unknown",
            "state": "merged" if merged else pr["state"].lower(),
            "created_at": created,
            "closed_at": closed,
            "merged_at": merged,
            "time_to_close_h": time_to_close,
            "additions": pr["additions"],
            "deletions": pr["deletions"],
            "real_commits": pr["commits"]["totalCount"],
            "comments": pr["comments"]["totalCount"] + pr["reviews"]["totalCount"],
        })
    df_prs = pd.DataFrame(prs)
    if not df_prs.empty:
        for col in ["created_at", "closed_at", "merged_at"]:
            df_prs[col] = pd.to_datetime(df_prs[col], utc=True)

    # --- Issues -----------------------------------------------------------
    progress.info("⚡ Loading issues...")
    issue_nodes = paginate_gql(
        """
        query($owner: String!, $name: String!, $cursor: String) {
          repository(owner: $owner, name: $name) {
            issues(first: 100, after: $cursor, orderBy: {field: CREATED_AT, direction: DESC}) {
              nodes {
                number
                title
                state
                createdAt
                closedAt
                author { login }
                labels(first: 10) { nodes { name } }
                comments { totalCount }
              }
              pageInfo { hasNextPage endCursor }
            }
          }
        }
        """,
        ["repository", "issues", "nodes"],
        ["repository", "issues", "pageInfo"],
        {"owner": REPO_OWNER, "name": REPO_NAME}
    )
    issues = []
    for i in issue_nodes:
        labels = [l["name"] for l in i["labels"]["nodes"]]
        issues.append({
            "number": i["number"],
            "title": i["title"][:60],
            "state": i["state"].lower(),
            "author": i["author"]["login"] if i.get("author") else "unknown",
            "created_at": i["createdAt"],
            "closed_at": i["closedAt"],
            "labels": ", ".join(labels),
            "comments": i["comments"]["totalCount"],
        })
    df_issues = pd.DataFrame(issues)
    if not df_issues.empty:
        for col in ["created_at", "closed_at"]:
            df_issues[col] = pd.to_datetime(df_issues[col], utc=True)

    # --- Branches ---------------------------------------------------------
    progress.info("⚡ Loading branches...")
    branch_nodes = paginate_gql(
        """
        query($owner: String!, $name: String!, $cursor: String) {
          repository(owner: $owner, name: $name) {
            refs(refPrefix: "refs/heads/", first: 100, after: $cursor) {
              nodes {
                name
                target { ... on Commit { committedDate } }
              }
              pageInfo { hasNextPage endCursor }
            }
          }
        }
        """,
        ["repository", "refs", "nodes"],
        ["repository", "refs", "pageInfo"],
        {"owner": REPO_OWNER, "name": REPO_NAME}
    )
    branches = []
    for b in branch_nodes:
        last_commit = b["target"].get("committedDate", "") if b.get("target") else ""
        branches.append({"name": b["name"], "last_commit": last_commit})
    df_branches = pd.DataFrame(branches)
    if not df_branches.empty:
        df_branches["last_commit"] = pd.to_datetime(df_branches["last_commit"], utc=True)

    progress.empty()
    return df_commits, df_prs, df_issues, df_branches, df_churn, df_author_lines, repo_info


# ---------------------------------------------------------------------------
# Load
# ---------------------------------------------------------------------------

df_commits, df_prs, df_issues, df_branches, df_churn, df_author_lines, repo_info = load_all()

# ---------------------------------------------------------------------------
# Sidebar
# ---------------------------------------------------------------------------

st.sidebar.title("ULearn Dashboard")
st.sidebar.caption(f"Repo: `{REPO_FULL}`")
st.sidebar.markdown(f"**Created:** {repo_info['created_at'].strftime('%d/%m/%Y')}")
st.sidebar.markdown(f"**Language:** {repo_info['language']}")
st.sidebar.markdown(f"**Size:** {repo_info['size_kb'] / 1024:.1f} MB")

# Date filter
today = datetime.now().date()
if not df_commits.empty:
    min_date = df_commits["date"].min().date()
else:
    min_date = today - timedelta(days=365)
max_date = today

default_start = max(min_date, datetime(2025, 9, 1).date())
date_range = st.sidebar.date_input(
    "Period",
    value=(default_start, today),
    min_value=min_date,
    max_value=today,
)

if len(date_range) == 2:
    start_date, end_date = pd.Timestamp(date_range[0], tz="UTC"), pd.Timestamp(date_range[1], tz="UTC") + pd.Timedelta(days=1)
else:
    start_date, end_date = pd.Timestamp(min_date, tz="UTC"), pd.Timestamp(max_date, tz="UTC") + pd.Timedelta(days=1)

# Filter dataframes
if not df_commits.empty:
    df_c = df_commits[(df_commits["date"] >= start_date) & (df_commits["date"] < end_date)]
else:
    df_c = df_commits

if not df_prs.empty:
    df_p = df_prs[(df_prs["created_at"] >= start_date) & (df_prs["created_at"] < end_date)]
else:
    df_p = df_prs

if not df_issues.empty:
    df_i = df_issues[(df_issues["created_at"] >= start_date) & (df_issues["created_at"] < end_date)]
else:
    df_i = df_issues

# Author filter
all_authors = sorted(df_c["author"].unique()) if not df_c.empty else []
selected_authors = st.sidebar.multiselect("Filter by author", all_authors, default=all_authors)

if selected_authors and not df_c.empty:
    df_c = df_c[df_c["author"].isin(selected_authors)]
if selected_authors and not df_p.empty:
    df_p = df_p[df_p["author"].isin(selected_authors)]

if st.sidebar.button("Refresh data"):
    st.cache_data.clear()
    st.rerun()

# ---------------------------------------------------------------------------
# Header KPIs
# ---------------------------------------------------------------------------

st.title("ULearn - GitHub Activity Dashboard")

real_commits_total = int(df_p["real_commits"].sum()) if not df_p.empty else 0
merged_count = len(df_p[df_p["state"] == "merged"]) if not df_p.empty else 0
total_lines = int(df_p["additions"].sum() + df_p["deletions"].sum()) if not df_p.empty else 0
avg_close = df_p["time_to_close_h"].mean() if not df_p.empty and df_p["time_to_close_h"].notna().any() else 0

k1, k2, k3, k4, k5, k6 = st.columns(6)
k1.metric("Real Commits", real_commits_total, help="Total commits across all PR branches (before squash)")
k2.metric("Squash Commits", len(df_c), help="Commits on main (after squash merge)")
k3.metric("Pull Requests", len(df_p))
k4.metric("PRs Merged", merged_count)
k5.metric("Avg PR Close (h)", f"{avg_close:.1f}")
k6.metric("Lines Changed", f"{total_lines:,}")

st.divider()

# ---------------------------------------------------------------------------
# Real Development Activity (PR-based, not squash-affected)
# ---------------------------------------------------------------------------

st.header("Real Development Activity")
st.caption("Based on PR data — reflects actual work before squash merge")

if not df_p.empty:
    col1, col2 = st.columns(2)

    with col1:
        # Real commits per author (sum of commits in their PRs)
        real_by_author = df_p.groupby("author").agg(
            real_commits=("real_commits", "sum"),
            prs=("number", "count"),
            additions=("additions", "sum"),
            deletions=("deletions", "sum"),
        ).reset_index()
        real_by_author = real_by_author.sort_values("real_commits", ascending=True)
        fig = px.bar(real_by_author, x="real_commits", y="author", orientation="h",
                     title="Real Commits by Author (before squash)", color="real_commits",
                     color_continuous_scale="Viridis")
        fig.update_layout(yaxis={"categoryorder": "total ascending"}, showlegend=False)
        st.plotly_chart(fig, use_container_width=True)

    with col2:
        # Lines changed per author (from PRs)
        lines_by_author = df_p.groupby("author").agg(
            additions=("additions", "sum"),
            deletions=("deletions", "sum"),
        ).reset_index()
        lines_by_author = lines_by_author.sort_values("additions", ascending=True)
        fig = go.Figure()
        fig.add_trace(go.Bar(y=lines_by_author["author"], x=lines_by_author["additions"],
                             name="Additions", orientation="h", marker_color="#22c55e"))
        fig.add_trace(go.Bar(y=lines_by_author["author"], x=lines_by_author["deletions"],
                             name="Deletions", orientation="h", marker_color="#ef4444"))
        fig.update_layout(title="Lines Changed by Author (from PRs)", barmode="group",
                          xaxis_title="Lines", yaxis_title="")
        st.plotly_chart(fig, use_container_width=True)

    # Weekly real commits (from merged PRs)
    merged_prs = df_p[df_p["state"] == "merged"].copy()
    if not merged_prs.empty:
        weekly_real = merged_prs.set_index("merged_at").resample("W").agg(
            real_commits=("real_commits", "sum"),
            additions=("additions", "sum"),
            deletions=("deletions", "sum"),
        ).reset_index()
        fig = go.Figure()
        fig.add_trace(go.Bar(x=weekly_real["merged_at"], y=weekly_real["real_commits"],
                             name="Real Commits", marker_color="#6366f1"))
        fig.update_layout(title="Real Commits per Week (from merged PRs)", xaxis_title="", yaxis_title="Commits")
        st.plotly_chart(fig, use_container_width=True)

        # Weekly lines changed
        fig = go.Figure()
        fig.add_trace(go.Bar(x=weekly_real["merged_at"], y=weekly_real["additions"],
                             name="Additions", marker_color="#22c55e"))
        fig.add_trace(go.Bar(x=weekly_real["merged_at"], y=-weekly_real["deletions"],
                             name="Deletions", marker_color="#ef4444"))
        fig.update_layout(title="Lines Changed per Week (from merged PRs)", barmode="relative",
                          xaxis_title="", yaxis_title="Lines")
        st.plotly_chart(fig, use_container_width=True)

    # Summary table
    st.subheader("Contributor Summary")
    summary_pr = df_p.groupby("author").agg(
        real_commits=("real_commits", "sum"),
        prs_total=("number", "count"),
        additions=("additions", "sum"),
        deletions=("deletions", "sum"),
        avg_pr_size=("additions", "mean"),
    ).reset_index()
    summary_pr["net_lines"] = summary_pr["additions"] - summary_pr["deletions"]
    summary_pr["avg_pr_size"] = summary_pr["avg_pr_size"].astype(int)
    summary_pr = summary_pr.sort_values("real_commits", ascending=False)
    st.dataframe(summary_pr, use_container_width=True, hide_index=True)

st.divider()

# ---------------------------------------------------------------------------
# Commits (main branch - squashed)
# ---------------------------------------------------------------------------

st.header("Commits (main branch)")
st.caption("Squash-merged commits — see 'Real Development Activity' above for actual work")

col1, col2 = st.columns(2)

with col1:
    if not df_c.empty:
        daily = df_c.set_index("date").resample("W").size().reset_index(name="commits")
        fig = px.area(daily, x="date", y="commits", title="Commits per Week")
        fig.update_layout(xaxis_title="", yaxis_title="Commits")
        st.plotly_chart(fig, use_container_width=True)
    else:
        st.info("No commit data")

with col2:
    if not df_c.empty:
        by_author = df_c["author"].value_counts().reset_index()
        by_author.columns = ["author", "commits"]
        fig = px.bar(by_author, x="commits", y="author", orientation="h", title="Commits by Author", color="commits", color_continuous_scale="Viridis")
        fig.update_layout(yaxis={"categoryorder": "total ascending"}, showlegend=False)
        st.plotly_chart(fig, use_container_width=True)
    else:
        st.info("No commit data")

# Code churn (from bulk stats API)
if not df_churn.empty:
    churn_filtered = df_churn[(df_churn["date"] >= start_date) & (df_churn["date"] < end_date)]
    if not churn_filtered.empty:
        fig = go.Figure()
        fig.add_trace(go.Bar(x=churn_filtered["date"], y=churn_filtered["additions"], name="Additions", marker_color="#22c55e"))
        fig.add_trace(go.Bar(x=churn_filtered["date"], y=-churn_filtered["deletions"], name="Deletions", marker_color="#ef4444"))
        fig.update_layout(title="Code Churn (Weekly)", barmode="relative", xaxis_title="", yaxis_title="Lines")
        st.plotly_chart(fig, use_container_width=True)

# Heatmap: commits by day of week / hour
if not df_c.empty:
    df_c_heat = df_c.copy()
    df_c_heat["dow"] = df_c_heat["date"].dt.day_name()
    df_c_heat["hour"] = df_c_heat["date"].dt.hour
    heatmap_data = df_c_heat.groupby(["dow", "hour"]).size().reset_index(name="count")
    heatmap_pivot = heatmap_data.pivot(index="dow", columns="hour", values="count").fillna(0)
    day_order = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    heatmap_pivot = heatmap_pivot.reindex([d for d in day_order if d in heatmap_pivot.index])
    fig = px.imshow(heatmap_pivot, title="Commit Activity Heatmap (Day x Hour)", color_continuous_scale="Viridis", aspect="auto")
    fig.update_layout(xaxis_title="Hour (UTC)", yaxis_title="")
    st.plotly_chart(fig, use_container_width=True)

st.divider()

# ---------------------------------------------------------------------------
# Pull Requests
# ---------------------------------------------------------------------------

st.header("Pull Requests")

col1, col2 = st.columns(2)

with col1:
    if not df_p.empty:
        pr_states = df_p["state"].value_counts().reset_index()
        pr_states.columns = ["state", "count"]
        colors = {"merged": "#a855f7", "closed": "#ef4444", "open": "#22c55e"}
        fig = px.pie(pr_states, values="count", names="state", title="PR Status", color="state", color_discrete_map=colors)
        st.plotly_chart(fig, use_container_width=True)
    else:
        st.info("No PR data")

with col2:
    if not df_p.empty:
        pr_by_author = df_p["author"].value_counts().reset_index()
        pr_by_author.columns = ["author", "prs"]
        fig = px.bar(pr_by_author, x="prs", y="author", orientation="h", title="PRs by Author", color="prs", color_continuous_scale="Viridis")
        fig.update_layout(yaxis={"categoryorder": "total ascending"}, showlegend=False)
        st.plotly_chart(fig, use_container_width=True)
    else:
        st.info("No PR data")

# PR timeline
if not df_p.empty:
    pr_weekly = df_p.set_index("created_at").resample("W").size().reset_index(name="prs")
    fig = px.bar(pr_weekly, x="created_at", y="prs", title="PRs Created per Week")
    fig.update_layout(xaxis_title="", yaxis_title="PRs")
    st.plotly_chart(fig, use_container_width=True)

# PR size distribution
if not df_p.empty:
    df_p_size = df_p.copy()
    df_p_size["total_changes"] = df_p_size["additions"] + df_p_size["deletions"]
    fig = px.histogram(df_p_size, x="total_changes", nbins=30, title="PR Size Distribution (lines changed)")
    fig.update_layout(xaxis_title="Lines Changed", yaxis_title="Count")
    st.plotly_chart(fig, use_container_width=True)

st.divider()

# ---------------------------------------------------------------------------
# Issues
# ---------------------------------------------------------------------------

st.header("Issues")

col1, col2 = st.columns(2)

with col1:
    if not df_i.empty:
        issue_states = df_i["state"].value_counts().reset_index()
        issue_states.columns = ["state", "count"]
        fig = px.pie(issue_states, values="count", names="state", title="Issue Status", color="state",
                     color_discrete_map={"open": "#f59e0b", "closed": "#22c55e"})
        st.plotly_chart(fig, use_container_width=True)
    else:
        st.info("No issue data")

with col2:
    if not df_i.empty and df_i["labels"].str.len().sum() > 0:
        all_labels = []
        for labels_str in df_i["labels"].dropna():
            if labels_str:
                all_labels.extend([l.strip() for l in labels_str.split(",")])
        if all_labels:
            label_counts = pd.DataFrame(Counter(all_labels).most_common(15), columns=["label", "count"])
            fig = px.bar(label_counts, x="count", y="label", orientation="h", title="Top Labels", color="count", color_continuous_scale="Viridis")
            fig.update_layout(yaxis={"categoryorder": "total ascending"}, showlegend=False)
            st.plotly_chart(fig, use_container_width=True)
        else:
            st.info("No labels found")
    else:
        st.info("No issue data")

# Issue velocity
if not df_i.empty:
    created_weekly = df_i.set_index("created_at").resample("W").size().reset_index(name="created")
    created_weekly.rename(columns={"created_at": "date"}, inplace=True)
    closed_i = df_i.dropna(subset=["closed_at"])
    if not closed_i.empty:
        closed_weekly = closed_i.set_index("closed_at").resample("W").size().reset_index(name="closed")
        closed_weekly.rename(columns={"closed_at": "date"}, inplace=True)
        velocity = created_weekly.merge(closed_weekly, on="date", how="outer").fillna(0)
        velocity = velocity.sort_values("date")
        fig = go.Figure()
        fig.add_trace(go.Scatter(x=velocity["date"], y=velocity["created"], name="Opened", line=dict(color="#f59e0b")))
        fig.add_trace(go.Scatter(x=velocity["date"], y=velocity["closed"], name="Closed", line=dict(color="#22c55e")))
        fig.update_layout(title="Issue Velocity (Weekly)", xaxis_title="", yaxis_title="Issues")
        st.plotly_chart(fig, use_container_width=True)

st.divider()

# ---------------------------------------------------------------------------
# Team Activity
# ---------------------------------------------------------------------------

st.header("Team Activity")

if not df_c.empty:
    author_weekly = df_c.groupby([pd.Grouper(key="date", freq="W"), "author"]).size().reset_index(name="commits")
    fig = px.area(author_weekly, x="date", y="commits", color="author", title="Team Activity Over Time")
    fig.update_layout(xaxis_title="", yaxis_title="Commits")
    st.plotly_chart(fig, use_container_width=True)

# Lines of code contributed per author
st.subheader("Lines of Code Contributed")
if df_author_lines.empty:
    st.warning("Code stats not available yet. GitHub may still be computing them. Click 'Refresh data' in the sidebar to retry.")
if not df_author_lines.empty:
    col1, col2 = st.columns(2)
    with col1:
        sorted_lines = df_author_lines.sort_values("additions", ascending=True)
        fig = go.Figure()
        fig.add_trace(go.Bar(y=sorted_lines["author"], x=sorted_lines["additions"], name="Additions", orientation="h", marker_color="#22c55e"))
        fig.add_trace(go.Bar(y=sorted_lines["author"], x=sorted_lines["deletions"], name="Deletions", orientation="h", marker_color="#ef4444"))
        fig.update_layout(title="Lines Contributed by Author", barmode="group", xaxis_title="Lines", yaxis_title="")
        st.plotly_chart(fig, use_container_width=True)
    with col2:
        sorted_net = df_author_lines.sort_values("net", ascending=True)
        colors = ["#22c55e" if v >= 0 else "#ef4444" for v in sorted_net["net"]]
        fig = px.bar(sorted_net, x="net", y="author", orientation="h", title="Net Lines (Additions - Deletions)")
        fig.update_traces(marker_color=colors)
        fig.update_layout(xaxis_title="Net Lines", yaxis_title="")
        st.plotly_chart(fig, use_container_width=True)

# Contributor summary table
if not df_c.empty:
    summary = df_c.groupby("author").agg(
        commits=("sha", "count"),
        first_commit=("date", "min"),
        last_commit=("date", "max"),
    ).reset_index()
    summary = summary.sort_values("commits", ascending=False)
    summary["first_commit"] = summary["first_commit"].dt.strftime("%Y-%m-%d")
    summary["last_commit"] = summary["last_commit"].dt.strftime("%Y-%m-%d")
    st.dataframe(summary, use_container_width=True, hide_index=True)

st.divider()

# ---------------------------------------------------------------------------
# Branches
# ---------------------------------------------------------------------------

st.header("Branches")

if not df_branches.empty:
    st.metric("Total Branches", len(df_branches))
    stale_cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=30)
    active = df_branches[df_branches["last_commit"] >= stale_cutoff]
    stale = df_branches[df_branches["last_commit"] < stale_cutoff]
    col1, col2 = st.columns(2)
    with col1:
        st.metric("Active (< 30 days)", len(active))
    with col2:
        st.metric("Stale (> 30 days)", len(stale))
    with st.expander("All branches"):
        display_branches = df_branches.copy()
        display_branches["last_commit"] = display_branches["last_commit"].dt.strftime("%Y-%m-%d")
        st.dataframe(display_branches.sort_values("last_commit", ascending=False), use_container_width=True, hide_index=True)

# ---------------------------------------------------------------------------
# Recent activity
# ---------------------------------------------------------------------------

st.divider()
st.header("Recent Commits")

if not df_c.empty:
    recent = df_c.head(20).copy()
    recent["date"] = recent["date"].dt.strftime("%Y-%m-%d %H:%M")
    st.dataframe(recent[["date", "author", "message"]], use_container_width=True, hide_index=True)

st.caption(f"Data cached for 10 minutes. Last load: {datetime.now().strftime('%H:%M:%S')}")
