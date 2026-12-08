"""The reader behind study S11 (scripts/terrads_labels.py), on made-up Terraform code."""

import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("terrads_labels", Path(__file__).parents[1] / "scripts" / "terrads_labels.py")
terrads = importlib.util.module_from_spec(spec)
spec.loader.exec_module(terrads)

CODE = '''
# resource "aws_ebs_volume" "commented" {}
locals { common = { Owner = "x", CostCenter = var.cc } }
variable "tags" {
  default = {}
}
resource "aws_ebs_volume" "merged" {
  tags = merge(local.common, { Name = "x" })
}
resource "aws_ebs_volume" "name_only" {
  tags = { Name = "${var.owner}-disk" }
}
resource "aws_ebs_volume" "outside" {
  tags = var.tags
}
resource "aws_ebs_volume" "none" {
  size = 3
}
resource "google_compute_disk" "labels" {
  labels = {
    "team-name" = "x"
    environment : "prod"
  }
}
resource "aws_ebs_volume" "old_block" {
  tags {
    Application = "x"
  }
}
resource "aws_ebs_volume" "old_map" {
  tags = "${merge("${var.tags}", map("Name", "${var.p}-x", "Project", "${var.p}"))}"
}
resource "aws_ebs_volume" "old_lines" {
  tags = "${merge("${var.tags}",
    map("Name", "${var.p}-data${count.index + 1}",
      "Project", "${var.p}"))}"
}
locals {
  group = "${merge(
    data.azurerm_resource_group.main.tags,
    map("source", "Terraform")
  )}"
}
resource "azurerm_managed_disk" "old_local" {
  name = "${format("%.22s", lower("${var.vm}-x"))}-${count.index}"
  tags = "${local.group}"
}
'''


def _read(files):
    return {r["name"]: (r["owner"], r["open"]) for r in terrads.repository(files)}


def test_owner_labels():
    assert _read({"a/main.tf": CODE}) == {
        "merged": (True, False), "name_only": (False, False), "outside": (False, True), "none": (False, False),
        "labels": (True, False), "old_block": (True, False), "old_map": (True, True), "old_lines": (True, True),
        "old_local": (False, True)}  # fmt: skip


def test_provider_wide_tags_reach_only_their_own_cloud():
    provider = 'provider "aws" {\n  default_tags {\n    tags = { Team = "x" }\n  }\n}\n'
    got = _read({"a/main.tf": CODE, "p.tf": provider})
    assert got["none"] == (True, False) and got["name_only"] == (True, False)
    disk = 'resource "google_compute_disk" "d" {\n  size = 1\n}\n'
    assert _read({"a/d.tf": disk, "p.tf": provider}) == {"d": (False, False)}
