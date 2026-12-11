"""Run the data, models and reports from churn.ipynb without a Jupyter kernel."""

import argparse
import ast
from hashlib import sha256
from importlib.metadata import version
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from unittest.mock import patch

import joblib
import matplotlib
import pandas as pd

matplotlib.use("Agg")

ROOT = Path(__file__).resolve().parent
OLIST = "Olist E-Commerce Public Dataset"
FILES = {
    "customers": ("olist_customers_dataset.csv", "customer_id customer_unique_id customer_state", "customer_id"),
    "orders": (
        "olist_orders_dataset.csv",
        "order_id customer_id order_status order_purchase_timestamp "
        "order_estimated_delivery_date order_delivered_customer_date",
        "order_id",
    ),
    "items": ("olist_order_items_dataset.csv", "order_id order_item_id product_id price freight_value", "order_id order_item_id"),
    "payments": (
        "olist_order_payments_dataset.csv",
        "order_id payment_sequential payment_type payment_installments payment_value",
        "order_id payment_sequential",
    ),
    "products": ("olist_products_dataset.csv", "product_id product_category_name product_weight_g", "product_id"),
    "cat_trans": (
        "product_category_name_translation.csv",
        "product_category_name product_category_name_english",
        "product_category_name",
    ),
    "reviews": ("olist_order_reviews_dataset.csv", "order_id review_score review_answer_timestamp", ""),
}
CHURN_INPUTS = ("customers", "orders", "items", "payments", "products", "cat_trans")
FORECAST_INPUTS = ("orders", "reviews")
CHURN_STATE = ("X_train", "y_train", "X_test", "y_test", "num_cols", "cat_cols")
FORECAST_STATE = ("series", "train", "test")


def notebook_cells():
    """Return executable cells by section, so Markdown edits do not invalidate the cache."""
    notebook = json.loads((ROOT / "churn.ipynb").read_text(encoding="utf-8"))
    sections = {}
    section = None
    for cell in notebook["cells"]:
        source = "".join(cell["source"])
        if cell["cell_type"] == "markdown" and source.startswith("## "):
            section = source.splitlines()[0].split(".", 1)[0].removeprefix("## ")
        elif cell["cell_type"] == "code" and source.strip():
            sections.setdefault(section, []).append(source)
    return sections


def extract(data_dir, names):
    frames = {}
    for name in names:
        path = data_dir / FILES[name][0]
        try:
            frames[name] = pd.read_csv(path)
        except (OSError, ValueError) as error:
            raise ValueError(f"{path}: {error}") from error
    return frames


def validate(frames):
    for name, frame in frames.items():
        filename, columns, key = FILES[name]
        missing = set(columns.split()).difference(frame.columns)
        if missing or frame.empty:
            raise ValueError(f"{filename}: empty table or missing columns {sorted(missing)}")
        if key and (frame[key.split()].isna().any().any() or frame.duplicated(key.split()).any()):
            raise ValueError(f"{filename}: missing or duplicate key ({key})")

    orders = frames["orders"]
    for column in ("order_purchase_timestamp", "order_estimated_delivery_date", "order_delivered_customer_date"):
        dates = pd.to_datetime(orders[column], errors="coerce")
        if (orders[column].notna() & dates.isna()).any():
            raise ValueError(f"{FILES['orders'][0]}: invalid dates in {column}")
        if column == "order_purchase_timestamp" and dates.isna().any():
            raise ValueError(f"{FILES['orders'][0]}: missing purchase timestamps")

    if "customers" in frames and (
        frames["customers"]["customer_unique_id"].isna().any()
        or not orders["customer_id"].isin(frames["customers"]["customer_id"]).all()
    ):
        raise ValueError(f"{FILES['orders'][0]} / {FILES['customers'][0]}: invalid customer IDs")
    if "reviews" in frames:
        reviews = frames["reviews"]
        dates = pd.to_datetime(reviews["review_answer_timestamp"], errors="coerce")
        if (reviews["review_answer_timestamp"].notna() & dates.isna()).any():
            raise ValueError(f"{FILES['reviews'][0]}: invalid review timestamps")
        if not reviews["review_score"].dropna().isin(range(1, 6)).all():
            raise ValueError(f"{FILES['reviews'][0]}: review scores must be between 1 and 5")


def run(source, state, label, *, result=False):
    filename = f"churn.ipynb:{label}"
    if not result:
        exec(compile(source, filename, "exec"), state)
        return None

    tree = ast.parse(source, filename)
    last = tree.body.pop()
    if not isinstance(last, ast.Expr):
        raise ValueError(f"{filename}: expected a table as the last expression")
    exec(compile(tree, filename, "exec"), state)
    return eval(compile(ast.Expression(last.value), filename, "eval"), state)


def source_without_csv(source, first_csv, first_calculation):
    """Separate setup and calculations from the original cell's CSV reads."""
    setup, separator, loading = source.partition(first_csv)
    _, calculation_marker, calculation = loading.partition(first_calculation)
    if not separator or not calculation_marker:
        raise ValueError(f"churn.ipynb: data loading changed around {first_csv!r}")
    return setup, calculation_marker + calculation


def transform_churn(data_dir, setup, calculation):
    print("churn: extract → validate → transform", flush=True)
    frames = extract(data_dir, CHURN_INPUTS)
    validate(frames)
    state = dict(frames)
    run(setup, state, "churn setup")
    run(calculation, state, "churn features")
    latest_purchase = state["orders"]["order_purchase_timestamp"].max().normalize()
    if state["users"]["first_date"].max() + pd.Timedelta(days=180) > latest_purchase:
        raise ValueError("olist_orders_dataset.csv: incomplete 180-day churn observation period")
    if not set(state["X_train"].index).isdisjoint(state["X_test"].index):
        raise ValueError("Churn training and holdout sets share customers")
    if any(set(state[target]) != {0, 1} for target in ("y_train", "y_test")):
        raise ValueError("Both churn classes must be present in training and holdout")
    return {key: state[key] for key in CHURN_STATE}


def transform_forecast(data_dir, churn_setup, setup, calculation, series_cell):
    print("forecast: extract → validate → transform", flush=True)
    frames = extract(data_dir, FORECAST_INPUTS)
    validate(frames)
    deals = frames["orders"]
    reviews = frames["reviews"]
    for column in ("order_purchase_timestamp", "order_delivered_customer_date", "order_estimated_delivery_date"):
        deals[column] = pd.to_datetime(deals[column])
    reviews["review_answer_timestamp"] = pd.to_datetime(reviews["review_answer_timestamp"])

    state = {"deals": deals, "reviews": reviews}
    run(churn_setup, state, "shared setup")
    run(setup, state, "forecast setup")
    run(calculation, state, "successful orders")
    run(series_cell, state, "daily series")
    if state["train"].empty or len(state["test"]) != state["HORIZON"]:
        raise ValueError("Insufficient North Star history for training and holdout")
    return {key: state[key] for key in FORECAST_STATE}


def plot_cell(source, state, label, names, *, result=False):
    from matplotlib import pyplot as plt

    plots = {}

    def capture():
        figure = plt.gcf()
        if len(plots) >= len(names):
            raise ValueError(f"churn.ipynb:{label}: unexpected number of charts")
        output = BytesIO()
        figure.savefig(output, format="png", dpi=140, bbox_inches="tight")
        plots[names[len(plots)]] = output.getvalue()
        plt.close(figure)

    with patch.object(plt, "show", side_effect=capture):
        table = run(source, state, label, result=result)
    if len(plots) != len(names):
        raise ValueError(f"churn.ipynb:{label}: expected {len(names)} charts, got {len(plots)}")
    return table, plots


def model_churn(prepared, setup, fit, evaluate, curves, importance, costs):
    state = dict(prepared)
    run(setup, state, "churn setup")
    run(fit, state, "churn models")
    run(evaluate, state, "churn evaluation")
    _, roc = plot_cell(curves, state, "ROC and calibration", ("roc-calibration",))
    _, features = plot_cell(importance, state, "feature importance", ("feature-importance",))
    run(costs, state, "threshold costs")

    return {
        "tables": {
            "metrics": state["metrics_df"],
            "feature-importance": state["fi_df"],
            "campaign-costs": state["table"].set_index("Стратегия рассылки"),
        },
        "plots": {**roc, **features},
        "summary": {
            "train_customers": len(state["y_train"]),
            "holdout_customers": len(state["y_test"]),
            "threshold": state["thr"],
            "best_holdout_model": state["best_model_name"],
        },
    }


def model_forecast(prepared, churn_setup, setup, helpers, tuning, evaluate, comparison, sensitivity, future):
    state = dict(prepared)
    run(churn_setup, state, "shared setup")
    run(setup, state, "forecast setup")
    run(helpers, state, "forecast functions")
    run(tuning, state, "forecast tuning")
    scores = run(evaluate, state, "forecast errors", result=True)
    errors, comparison_plot = plot_cell(comparison, state, "forecast comparison", ("holdout-forecast",), result=True)
    scenarios = run(sensitivity, state, "forecast sensitivity", result=True)
    _, future_plots = plot_cell(future, state, "future forecast", ("future-forecast", "forecast-components"))
    final = state["final"].set_index("ds")
    return {
        "tables": {
            "tuning": state["tuning"].reset_index(drop=True),
            "metrics": scores,
            "largest-errors": errors,
            "sensitivity": scenarios,
            "daily-forecast": final[["yhat", "yhat_lower", "yhat_upper"]],
        },
        "plots": {**comparison_plot, **future_plots},
        "summary": {
            "seasonality_mode": state["mode"],
            "changepoint_prior_scale": float(state["scale"]),
            "validation_gap_days": state["GAP"],
            "holdout_days": len(state["test"]),
            "days_in_interval": int(state["inside"].sum()),
            "forecast_total": float(final["yhat"].sum()),
        },
    }


def fingerprint(*parts):
    return sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def inputs_fingerprint(data_dir, names):
    checksums = {}
    for name in names:
        path = data_dir / FILES[name][0]
        with path.open("rb") as file:
            checksums[name] = sha256(file.read()).hexdigest()
    return checksums


def cached(cache_dir, name, key, compute):
    directory = cache_dir / name
    path = directory / f"{key}.joblib"
    if path.exists():
        print(f"{name}: cache hit", flush=True)
        return joblib.load(path)
    print(f"{name}: cache miss", flush=True)
    value = compute()
    directory.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=directory, suffix=".tmp", delete=False) as file:
        pending = Path(file.name)
    try:
        joblib.dump(value, pending, compress=3)
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)
    return value


def report(output_dir, results):
    output_dir.mkdir(parents=True, exist_ok=True)
    for name, table in results["tables"].items():
        table.to_csv(output_dir / f"{name}.csv", encoding="utf-8-sig")
    for name, content in results["plots"].items():
        (output_dir / f"{name}.png").write_bytes(content)
    (output_dir / "summary.json").write_text(
        json.dumps(results["summary"], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Report: {output_dir}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data" / OLIST)
    parser.add_argument("--cache-dir", type=Path, default=ROOT / ".cache" / "churn-pipeline")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "artifacts")
    args = parser.parse_args()

    cells = notebook_cells()
    churn_data, churn_fit = cells["3"]
    churn_evaluation, churn_curves, churn_importance = cells["4"]
    (churn_costs,) = cells["5"]
    (forecast_data, forecast_series, forecast_helpers, forecast_tuning,
     forecast_evaluation, forecast_comparison, forecast_sensitivity, forecast_future) = cells["6"]
    churn_setup, churn_transform = source_without_csv(
        churn_data, "customers = pd.read_csv(", "orders['order_purchase_timestamp'] =",
    )
    forecast_setup, forecast_transform = source_without_csv(
        forecast_data, "deals = pd.read_csv(", "last_score =",
    )

    common_key = fingerprint(
        sha256(Path(__file__).read_bytes()).hexdigest(),
        sys.version,
        {lib: version(lib) for lib in ("pandas", "numpy", "joblib")},
    )
    churn_key = fingerprint(common_key, inputs_fingerprint(args.data_dir, CHURN_INPUTS), churn_data)
    forecast_key = fingerprint(
        common_key, inputs_fingerprint(args.data_dir, FORECAST_INPUTS), churn_setup, forecast_data, forecast_series,
    )
    plot_version = version("matplotlib")
    thread_settings = {
        name: os.environ.get(name)
        for name in ("OMP_NUM_THREADS", "OMP_THREAD_LIMIT", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")
    }
    churn_model_key = fingerprint(
        churn_key, plot_version, version("scikit-learn"), version("scipy"), version("xgboost"),
        os.cpu_count(), thread_settings,
        churn_fit, churn_evaluation, churn_curves, churn_importance, churn_costs,
    )
    forecast_model_key = fingerprint(
        forecast_key, plot_version, version("prophet"), version("cmdstanpy"), version("scikit-learn"),
        forecast_helpers, forecast_tuning, forecast_evaluation, forecast_comparison,
        forecast_sensitivity, forecast_future,
    )

    churn_prepared = cached(
        args.cache_dir, "churn-transform", churn_key,
        lambda: transform_churn(args.data_dir, churn_setup, churn_transform),
    )
    churn_report = cached(
        args.cache_dir, "churn-model", churn_model_key,
        lambda: model_churn(
            churn_prepared, churn_setup, churn_fit, churn_evaluation,
            churn_curves, churn_importance, churn_costs,
        ),
    )

    forecast_prepared = cached(
        args.cache_dir, "forecast-transform", forecast_key,
        lambda: transform_forecast(args.data_dir, churn_setup, forecast_setup, forecast_transform, forecast_series),
    )
    forecast_report = cached(
        args.cache_dir, "forecast-model", forecast_model_key,
        lambda: model_forecast(
            forecast_prepared, churn_setup, forecast_setup, forecast_helpers, forecast_tuning,
            forecast_evaluation, forecast_comparison, forecast_sensitivity, forecast_future,
        ),
    )
    report(args.output_dir / "churn", churn_report)
    report(args.output_dir / "forecast", forecast_report)


if __name__ == "__main__":
    main()
