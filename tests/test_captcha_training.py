import base64
import csv
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from captcha_training import (
    _export_model_weights,
    _import_ml_dependencies,
    _split_samples_by_image,
    build_model,
    decode_image_data_url,
    import_labeled_batch,
    normalize_digits,
    predict_batch,
    read_batch_review_rows,
    read_labels,
    save_batch_review_label,
    save_unlabeled_batch_sample,
    save_labeled_sample,
    validate_dataset,
)
from captcha_inference import load_model as load_lightweight_model
from captcha_inference import predict_image as predict_lightweight_image


class ModelArchitectureTest(unittest.TestCase):
    def test_uses_one_shared_classifier_for_all_digit_positions(self):
        model = build_model(sequence_length=4)

        self.assertEqual(model.output_shape, (None, 4, 10))
        self.assertEqual(model.get_layer("foreground_contrast").get_config()["scale"], -1.0)
        self.assertEqual(
            model.get_layer("position_features").output.shape,
            (None, 4, 50, 40, 3),
        )
        self.assertEqual(
            model.get_layer("shared_digit_classifier").output.shape,
            (None, 4, 10),
        )
        self.assertLess(model.count_params(), 70_000)

    def test_lightweight_export_matches_keras_prediction(self):
        np, Image, _tf = _import_ml_dependencies()
        model = build_model(sequence_length=4)
        classifier = model.get_layer("shared_digit_classifier").layer
        dense = classifier.layers[-1]
        kernel, bias = dense.get_weights()
        kernel[:] = (
            np.arange(kernel.size, dtype="float32").reshape(kernel.shape) % 17 - 8
        ) / 1000.0
        bias[:] = np.arange(10, dtype="float32") / 100.0
        dense.set_weights([kernel, bias])
        image = Image.new("RGB", (160, 50))
        pixels = image.load()
        for y in range(50):
            for x in range(160):
                pixels[x, y] = ((x * 3) % 256, (y * 5) % 256, (x + y) % 256)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        image_bytes = buffer.getvalue()
        expected_probabilities = model.predict(
            np.asarray(image, dtype="float32")[np.newaxis, ...] / 255.0,
            verbose=0,
        )[0]
        expected_text = "".join(
            str(int(index)) for index in np.argmax(expected_probabilities, axis=-1)
        )
        expected_confidence = float(
            np.min(np.max(expected_probabilities, axis=-1))
        )

        with tempfile.TemporaryDirectory() as temporary:
            model_dir = Path(temporary)
            _export_model_weights(
                model,
                {"sequence_length": 4},
                model_dir / "captcha_model.ftmodel",
            )
            actual_text, actual_confidence = predict_lightweight_image(
                image_bytes, load_lightweight_model(model_dir)
            )

        self.assertEqual(actual_text, expected_text)
        self.assertAlmostEqual(actual_confidence, expected_confidence, places=5)


class DigitNormalizationTest(unittest.TestCase):
    def test_normalizes_persian_arabic_and_ascii_digits(self):
        self.assertEqual(normalize_digits("۰١2۳"), "0123")

    def test_rejects_non_digits(self):
        with self.assertRaises(ValueError):
            normalize_digits("۱۲A۴")


class DataUrlTest(unittest.TestCase):
    def test_decodes_image_data_url(self):
        payload = base64.b64encode(b"image-bytes").decode("ascii")
        self.assertEqual(
            decode_image_data_url(f"data:image/png;base64,{payload}"),
            b"image-bytes",
        )

    def test_rejects_non_image_data_url(self):
        with self.assertRaises(ValueError):
            decode_image_data_url("https://example.test/captcha.png")


class DatasetTest(unittest.TestCase):
    def test_split_keeps_duplicate_images_out_of_opposite_partition(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            samples = []
            for index, (content, label) in enumerate(
                [
                    (b"same", "12345"),
                    (b"same", "12345"),
                    (b"two", "23456"),
                    (b"three", "34567"),
                    (b"four", "45678"),
                ]
            ):
                image_path = root / f"{index}.png"
                image_path.write_bytes(content)
                samples.append((image_path, label))

            train, validation = _split_samples_by_image(samples)

            train_contents = {path.read_bytes() for path, _label in train}
            validation_contents = {path.read_bytes() for path, _label in validation}
            self.assertTrue(train)
            self.assertTrue(validation)
            self.assertTrue(train_contents.isdisjoint(validation_contents))

    def test_split_rejects_conflicting_labels_for_identical_image(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "first.png"
            second = root / "second.png"
            first.write_bytes(b"same")
            second.write_bytes(b"same")

            with self.assertRaisesRegex(ValueError, "برچسب‌های متفاوت"):
                _split_samples_by_image(
                    [(first, "12345"), (second, "54321")]
                )

    def test_saves_image_and_normalized_label(self):
        with tempfile.TemporaryDirectory() as temporary:
            dataset_dir = Path(temporary)
            image_path = save_labeled_sample(
                dataset_dir, b"png", "۱۲۳۴۵", expected_length=5
            )

            self.assertEqual(image_path.read_bytes(), b"png")
            self.assertEqual(read_labels(dataset_dir), [(f"images/{image_path.name}", "12345")])
            samples, length = validate_dataset(dataset_dir, expected_length=5)
            self.assertEqual(samples, [(image_path, "12345")])
            self.assertEqual(length, 5)

    def test_rejects_wrong_label_length_without_writing(self):
        with tempfile.TemporaryDirectory() as temporary:
            dataset_dir = Path(temporary)
            with self.assertRaises(ValueError):
                save_labeled_sample(dataset_dir, b"png", "۱۲۳", expected_length=5)
            self.assertEqual(read_labels(dataset_dir), [])

    def test_imports_completed_excel_editable_batch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            batch_dir = root / "batch"
            dataset_dir = root / "dataset"
            save_unlabeled_batch_sample(batch_dir, b"first", 1)
            save_unlabeled_batch_sample(batch_dir, b"second", 2)
            labels_path = batch_dir / "labels.csv"
            with labels_path.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=["filename", "label"])
                writer.writeheader()
                writer.writerow({"filename": "images/captcha-000001.png", "label": "۱۲۳۴۵"})
                writer.writerow({"filename": "images/captcha-000002.png", "label": "67890"})

            self.assertEqual(import_labeled_batch(batch_dir, dataset_dir, 5), 2)
            rows = read_labels(dataset_dir)
            self.assertEqual([label for _, label in rows], ["12345", "67890"])

    def test_batch_import_reads_existing_labels_only_once(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            batch_dir = root / "batch"
            dataset_dir = root / "dataset"
            save_unlabeled_batch_sample(batch_dir, b"first", 1)
            save_unlabeled_batch_sample(batch_dir, b"second", 2)
            labels_path = batch_dir / "labels.csv"
            with labels_path.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=["filename", "label"])
                writer.writeheader()
                writer.writerow({"filename": "images/captcha-000001.png", "label": "12345"})
                writer.writerow({"filename": "images/captcha-000002.png", "label": "67890"})

            with patch("captcha_training.read_labels", wraps=read_labels) as measured:
                imported = import_labeled_batch(batch_dir, dataset_dir, 5)

        self.assertEqual(imported, 2)
        self.assertEqual(measured.call_count, 1)

    def test_batch_import_rolls_back_all_new_files_if_commit_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            batch_dir = root / "batch"
            dataset_dir = root / "dataset"
            existing_path = save_labeled_sample(
                dataset_dir, b"existing", "54321", expected_length=5
            )
            existing_labels = read_labels(dataset_dir)
            save_unlabeled_batch_sample(batch_dir, b"first", 1)
            save_unlabeled_batch_sample(batch_dir, b"second", 2)
            labels_path = batch_dir / "labels.csv"
            with labels_path.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=["filename", "label"])
                writer.writeheader()
                writer.writerow({"filename": "images/captcha-000001.png", "label": "12345"})
                writer.writerow({"filename": "images/captcha-000002.png", "label": "67890"})
            replace = os.replace
            replace_calls = 0

            def fail_third_replace(source, destination):
                nonlocal replace_calls
                replace_calls += 1
                if replace_calls == 3:
                    raise OSError("commit failed")
                return replace(source, destination)

            with (
                patch("captcha_training.os.replace", side_effect=fail_third_replace),
                self.assertRaisesRegex(OSError, "commit failed"),
            ):
                import_labeled_batch(batch_dir, dataset_dir, 5)

            images_dir = dataset_dir / "images"
            remaining_images = {path.name for path in images_dir.iterdir()}
            remaining_labels = read_labels(dataset_dir)

        self.assertEqual(remaining_labels, existing_labels)
        self.assertEqual(remaining_images, {existing_path.name})

    def test_import_skips_images_already_in_dataset(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            batch_dir = root / "batch"
            dataset_dir = root / "dataset"
            save_labeled_sample(dataset_dir, b"same", "12345", expected_length=5)
            save_unlabeled_batch_sample(batch_dir, b"same", 1)
            save_unlabeled_batch_sample(batch_dir, b"new", 2)
            labels_path = batch_dir / "labels.csv"
            with labels_path.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=["filename", "label"])
                writer.writeheader()
                writer.writerow({"filename": "images/captcha-000001.png", "label": "12345"})
                writer.writerow({"filename": "images/captcha-000002.png", "label": "67890"})

            self.assertEqual(import_labeled_batch(batch_dir, dataset_dir, 5), 1)
            self.assertEqual(
                [label for _, label in read_labels(dataset_dir)],
                ["12345", "67890"],
            )

    def test_import_rejects_duplicate_image_with_different_label(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            batch_dir = root / "batch"
            dataset_dir = root / "dataset"
            save_labeled_sample(dataset_dir, b"same", "12345", expected_length=5)
            save_unlabeled_batch_sample(batch_dir, b"same", 1)
            labels_path = batch_dir / "labels.csv"
            with labels_path.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=["filename", "label"])
                writer.writeheader()
                writer.writerow({"filename": "images/captcha-000001.png", "label": "54321"})

            with self.assertRaisesRegex(ValueError, "قبلاً با برچسب دیگری"):
                import_labeled_batch(batch_dir, dataset_dir, 5)
            self.assertEqual(
                [label for _, label in read_labels(dataset_dir)],
                ["12345"],
            )

    def test_rejects_incomplete_batch_before_changing_dataset(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            batch_dir = root / "batch"
            dataset_dir = root / "dataset"
            save_unlabeled_batch_sample(batch_dir, b"image", 1)

            with self.assertRaisesRegex(ValueError, "ردیف 2"):
                import_labeled_batch(batch_dir, dataset_dir, 5)
            self.assertEqual(read_labels(dataset_dir), [])

    def test_predicts_batch_into_third_column_and_reports_exact_match(self):
        with tempfile.TemporaryDirectory() as temporary:
            batch_dir = Path(temporary) / "batch"
            save_unlabeled_batch_sample(batch_dir, b"first", 1)
            save_unlabeled_batch_sample(batch_dir, b"second", 2)
            labels_path = batch_dir / "labels.csv"
            with labels_path.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=["filename", "label"])
                writer.writeheader()
                writer.writerow({"filename": "images/captcha-000001.png", "label": "۱۲۳۴۵"})
                writer.writerow({"filename": "images/captcha-000002.png", "label": "67890"})

            model_bundle = object()
            with (
                patch("captcha_training.load_model", return_value=model_bundle) as load,
                patch(
                    "captcha_training.predict_image",
                    side_effect=[("12345", 0.9), ("67891", 0.8)],
                ) as predict,
            ):
                result = predict_batch(batch_dir, Path(temporary) / "model")

            load.assert_called_once_with(Path(temporary) / "model")
            self.assertEqual(
                [call.args[0] for call in predict.call_args_list],
                [b"first", b"second"],
            )
            with labels_path.open("r", encoding="utf-8-sig", newline="") as stream:
                reader = csv.DictReader(stream)
                self.assertEqual(reader.fieldnames, ["filename", "label", "prediction"])
                rows = list(reader)
            self.assertEqual([row["prediction"] for row in rows], ["12345", "67891"])
            self.assertEqual(result["count"], 2)
            self.assertEqual(result["matches"], 1)
            self.assertEqual(result["evaluated"], 2)
            self.assertEqual(result["exact_match"], 0.5)

    def test_batch_prediction_failure_preserves_original_csv(self):
        with tempfile.TemporaryDirectory() as temporary:
            batch_dir = Path(temporary) / "batch"
            save_unlabeled_batch_sample(batch_dir, b"first", 1)
            save_unlabeled_batch_sample(batch_dir, b"second", 2)
            labels_path = batch_dir / "labels.csv"
            original = labels_path.read_bytes()

            with (
                patch("captcha_training.load_model", return_value=object()),
                patch(
                    "captcha_training.predict_image",
                    side_effect=[("12345", 0.9), RuntimeError("prediction failed")],
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "prediction failed"):
                    predict_batch(batch_dir, Path(temporary) / "model")

            self.assertEqual(labels_path.read_bytes(), original)
            self.assertFalse(labels_path.with_suffix(".tmp").exists())

    def test_reads_predictions_for_review_and_normalizes_existing_label(self):
        with tempfile.TemporaryDirectory() as temporary:
            batch_dir = Path(temporary) / "batch"
            image_path = save_unlabeled_batch_sample(batch_dir, b"image", 1)
            labels_path = batch_dir / "labels.csv"
            with labels_path.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(
                    stream, fieldnames=["filename", "label", "prediction"]
                )
                writer.writeheader()
                writer.writerow(
                    {
                        "filename": "images/captcha-000001.png",
                        "label": "۱۲۳۴۵",
                        "prediction": "12346",
                    }
                )

            rows = read_batch_review_rows(batch_dir, 5)

            self.assertEqual(
                rows,
                [
                    {
                        "filename": "images/captcha-000001.png",
                        "image_path": str(image_path.resolve()),
                        "label": "12345",
                        "prediction": "12346",
                    }
                ],
            )

    def test_saves_one_reviewed_label_without_changing_other_columns(self):
        with tempfile.TemporaryDirectory() as temporary:
            batch_dir = Path(temporary) / "batch"
            save_unlabeled_batch_sample(batch_dir, b"first", 1)
            save_unlabeled_batch_sample(batch_dir, b"second", 2)
            labels_path = batch_dir / "labels.csv"
            with labels_path.open("w", encoding="utf-8-sig", newline="") as stream:
                writer = csv.DictWriter(
                    stream,
                    fieldnames=["filename", "label", "prediction", "note"],
                )
                writer.writeheader()
                writer.writerow(
                    {
                        "filename": "images/captcha-000001.png",
                        "label": "",
                        "prediction": "12345",
                        "note": "keep",
                    }
                )
                writer.writerow(
                    {
                        "filename": "images/captcha-000002.png",
                        "label": "",
                        "prediction": "67890",
                        "note": "also keep",
                    }
                )

            result = save_batch_review_label(
                batch_dir, "images/captcha-000001.png", "۱۲۳۴۵", 5
            )

            self.assertEqual(result, "12345")
            with labels_path.open("r", encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(rows[0]["label"], "12345")
            self.assertEqual(rows[0]["prediction"], "12345")
            self.assertEqual(rows[0]["note"], "keep")
            self.assertEqual(rows[1]["label"], "")
            self.assertEqual(rows[1]["note"], "also keep")
            self.assertFalse(labels_path.with_suffix(".tmp").exists())

    def test_invalid_review_label_preserves_batch_csv(self):
        with tempfile.TemporaryDirectory() as temporary:
            batch_dir = Path(temporary) / "batch"
            save_unlabeled_batch_sample(batch_dir, b"image", 1)
            labels_path = batch_dir / "labels.csv"
            original = labels_path.read_bytes()

            with self.assertRaisesRegex(ValueError, "دقیقاً 5 رقم"):
                save_batch_review_label(
                    batch_dir, "images/captcha-000001.png", "1234", 5
                )

            self.assertEqual(labels_path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
