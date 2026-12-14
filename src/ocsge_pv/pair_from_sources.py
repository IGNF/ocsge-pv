"""Photovoltaic farm data pairing tool

Establishes links between declaration data and remote detection data
when they match a same photovoltaic installation.

The only mandatory argument is the path to a JSON configuration file.
The environment variable OCSGE_PV_RESOURCE_DIR describes the path to
<repo>/src/ocsge_pv/resources or a copy of this directory. If empty or
unset, /app/src/ocsge_pv/resources will be used instead.
See cli_arg_parser for optionnal arguments.
Documentation for the configuration file is provided:
    * annotated schema: src/ocsge_pv/resources/pair_config.schema.json
    * example: tests/fixture/pair_config.ok.json

This file contains the following functions :
    * cli_arg_parser - parse CLI arguments
    * delete_before_matching - delete old conflicting declarations
    * delete_after_matching - delete conflicting pairs after matching
    * load_configuration - returns validated configuration from file
    * insert_new - write new pairs to output data table
    * main - main function of the script
"""

# -- IMPORTS


## from stdlib
import argparse
import json
import logging
import os
import sys
import traceback
from copy import deepcopy
from datetime import datetime
from os import getenv
from pathlib import Path

## third party
import jsonschema
import psycopg
from osgeo import ogr, osr
from psycopg import sql

# from current project
from ocsge_pv import delete_data
from ocsge_pv.custom_logging import LoggerInterface

# -- GLOBALS --


NAME = "pair_from_sources"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s(%(funcName)s) %(levelname)s: %(message)s",
)
logging.captureWarnings(True)
_base_logger = logging.getLogger(name=NAME)
_user_logger = LoggerInterface(_base_logger, "USER || ")
_admin_logger = LoggerInterface(_base_logger, "")
ogr.UseExceptions()
osr.UseExceptions()


# -- FUNCTIONS --


def cli_arg_parser() -> argparse.Namespace:
    """Parse CLI arguments

    Extract execution parameters from sys.argv

    Returns:
        argparse.Namespace: processed arguments
    """
    parser = argparse.ArgumentParser(
        prog=NAME,
        description=("Establishes links between declaration data and remote detection data"),
    )
    parser.add_argument("path", type=Path, help="the path of the configuration file for %(prog)s")
    parser.add_argument(
        "-v",
        "--verbose",
        dest="verbose",
        action="store_true",
        help="Output more logs (Equivalent to --logging_level=DEBUG)",
    )
    parser.add_argument(
        "--logging_level",
        choices=["ERROR", "WARNING", "INFO", "DEBUG"],
        dest="logging_level",
        default=getenv("OCSGE_PV_LOGGING_LEVEL", None),
        help="Explicit minimal log level: 'ERROR', 'WARNING', 'INFO' (default), 'DEBUG'. (Overrides option -v/--verbose.)",
    )
    parser.add_argument(
        "--a_pfx",
        "--admin_prefix",
        dest="admin_prefix",
        default=getenv("OCSGE_PV_LOGGING_ADMIN_PREFIX", None),
        help="Desired prefix for restricted (admin level) log messages. Defaults to no prefix.",
    )
    parser.add_argument(
        "--u_pfx",
        "--user_prefix",
        dest="user_prefix",
        default=getenv("OCSGE_PV_LOGGING_USER_PREFIX", None),
        help="Desired prefix for public (unprivileged, user level) log messages. Defaults to 'USER || '.",
    )
    return parser.parse_args()


def delete_before_matching(output_conf: dict, id_set: set[dict]) -> None:
    """Delete older conflicting declarations from the link table

    Delete the targeted declarations and their associated pairs

    Args:
        output_conf: output database information
        id_set: set of targeted declarations' identifiers
    """
    try:
        delete_data.delete_declarations(output_conf, id_set)
    except Exception as exc:
        _user_logger.error(f"Failed deleting the following declarations: {id_set}")
        raise exc


def delete_after_matching(output_conf: dict, link_set: set[tuple]) -> None:
    """Delete older conflicting pairs from the link table

    Args:
        output_conf: output database information
        link_set: set of pairs to delete, in the form
            (declaration_id: int, detection_id: int)
    """
    deleted_pairs_count = 0
    pairs_list = []
    for link_tuple in link_set:
        pair = {
            "declaration": link_tuple[0],
            "detection": link_tuple[1],
        }
        pairs_list.append(pair)
    try:
        delete_data.delete_pairs(output_conf, pairs_list)
    except Exception as exc:
        _user_logger.error(f"Failed deleting the following pairs: {link_set}")
        raise exc


def insert_new(output_conf: dict, link_set: set[tuple]) -> None:
    """Insert new pairs in the link table

    Args:
        output_conf: output database information
        link_set: set of pairs to insert, in the form
            (declaration_id: int, detection_id: int)
    """
    new_pairs_count = 0
    with psycopg.connect(output_conf["_pg_string"]) as conn:
        cur = conn.cursor()
        try:
            with conn.transaction():
                for link_tuple in link_set:
                    _user_logger.debug(f"Inserting pair {link_tuple}.")
                    cur.execute(
                        sql.SQL(
                            "INSERT INTO {table} ({dec_key}, {det_key}) VALUES (%s, %s)"
                        ).format(
                            table=sql.Identifier(
                                output_conf["schema"],
                                output_conf["tables"]["links"],
                            ),
                            dec_key=sql.Identifier("declaration_id"),
                            det_key=sql.Identifier("detection_id"),
                        ),
                        link_tuple,
                    )
                    new_pairs_count += 1
        except Exception as exc:
            _admin_logger.error(traceback.format_exc())
            _user_logger.error(f"Error while inserting pair {link_tuple}.")
            conn.rollback()
            raise exc
    _user_logger.debug(f"{new_pairs_count} new pairs inserted in database.")


def load_configuration(path: Path) -> dict:
    """Returns validated configuration from file

    Args:
        path: path to the configuration file

    Raises:
        jonschema.ValidationError: The configuration file does not
            match the validation schema

    Returns:
        The configuration object translated from the input file
    """
    try:
        resource_dir = os.environ.get("OCSGE_PV_RESOURCE_DIR")
        if resource_dir is None or resource_dir.strip() == "":
            resource_dir = "/app/src/ocsge_pv/resources"
        validation_schema_path = Path(resource_dir, "pair_config.schema.json")
        with open(path, encoding="utf-8") as config_file:
            config_str = config_file.read()
        source_configuration = json.loads(config_str)
        with open(validation_schema_path, encoding="utf-8") as schema_file:
            schema_str = schema_file.read()
        schema = json.loads(schema_str)
        jsonschema.validate(source_configuration, schema)
        modified_configuration = deepcopy(source_configuration)
        modified_configuration["main_database"]["_pg_string"] = (
            "host="
            + modified_configuration["main_database"]["host"]
            + " port="
            + str(modified_configuration["main_database"]["port"])
            + " dbname="
            + modified_configuration["main_database"]["name"]
            + " user="
            + modified_configuration["main_database"]["user"]
            + " password="
            + modified_configuration["main_database"]["password"]
        )
        return modified_configuration
    except Exception as exc:
        _admin_logger.error(traceback.format_exc())
        _user_logger.error(f"Failed loading configuration '{path}'.")
        raise exc


# -- PROCESSING FUNCTIONS --


def check_declared_parcels(data_layer: ogr.Layer) -> set[int]:
    """Check for duplicate parcels in declarations

    When multiple declarations, for the same installation year,
    have at least one common selected parcel, only the most recent
    declaration is deemed correct. The rest is discarded, and thus
    marked for deletion.

    Args:
        data_layer: declarations data layer

    Returns:
        id sequence for declarations to delete
    """
    # Create the set of id to delete
    deletion_set = set()
    deletion_cause_dict = {}
    # Create a parcels dict with a more useful structure
    parcels_dict = {}
    for feature in data_layer:
        feature_id = feature.GetFID()
        parcels_string = feature.GetField("num_parcelles")
        if parcels_string is None or parcels_string == "":
            deletion_set.add(feature_id)
            if feature_id not in deletion_cause_dict:
                deletion_cause_dict[feature_id] = set()
            cause = "No associated cadastral parcel"
            deletion_cause_dict[feature_id].add(cause)
        else:
            parcels_list = parcels_string.split(";")
            feature_year = feature.GetFieldAsDateTime("date_insta")[0]
            feature_creation_date = feature.GetField("creation").replace("/", "-")
            for parcel_idu in parcels_list:
                if parcel_idu not in parcels_dict:
                    parcels_dict[parcel_idu] = {}
                if feature_year not in parcels_dict[parcel_idu]:
                    parcels_dict[parcel_idu][feature_year] = {}
                parcels_dict[parcel_idu][feature_year][feature_creation_date] = feature_id
    # Fill the set of id to delete
    for idu in list(parcels_dict):
        for year in list(parcels_dict[idu]):
            # Check declarations for a specific parcel and installation year
            # Find the most recent declaration in this setting
            last_creation = None
            for creation_iso in list(parcels_dict[idu][year]):
                creation_object = datetime.fromisoformat(creation_iso)
                if last_creation is None or last_creation < creation_object:
                    last_creation = creation_object
            # Mark any older declaration for deletion
            for creation_iso in list(parcels_dict[idu][year]):
                creation_object = datetime.fromisoformat(creation_iso)
                detection_id = parcels_dict[idu][year][creation_iso]
                if creation_object < last_creation:
                    deletion_set.add(detection_id)
                    if detection_id not in deletion_cause_dict:
                        deletion_cause_dict[detection_id] = set()
                    cause = (
                        "Geometry overlaps with a more recent dossier "
                        + f"with the same effective installation year {year})"
                    )
                    deletion_cause_dict[detection_id].add(cause)
    del_list = list(deletion_set)
    _user_logger.warning(f"Declarations deletion list = {del_list} (Count: {len(del_list)})")
    for fid in del_list:
        message = (
            f"Declaration dossier {fid} will be deleted. (Cause·s: {str(deletion_cause_dict[fid])})"
        )
        _user_logger.warning(message)
    return deletion_set


def match_dec_to_det(
    dec_layer: ogr.Layer,
    det_layer: ogr.Layer,
    link_layer: ogr.Layer,
    transform: osr.CoordinateTransformation,
    need_swap: bool,
) -> dict[set[dict]]:
    """Declarations VS detections matching function

    Args:
        dec_layer: declarations OGR layer
        det_layer: detections OGR layer
        link_layer: pairings OGR layer
        transform: OSR coordinates transformation
            from declaration to detection
        need_swap: axis swapping need in this transformation

    Returns:
        Pairs to create or delete
            {
                "new": set(
                    (declaration_fid: int, detection_fid: int),
                    ...
                ),
                "del": set(
                    (declaration_fid: int, detection_fid: int),
                    ...
                )
            }
    """
    result = {"new": set(), "del": set()}
    del_cause_dict = {}
    ignored_old_links_count = 0
    ignored_new_links_count = 0
    det_uid_index = None
    for det_feature in det_layer:
        linked_dec_dict = {}
        old_linked_dec_set = set()
        if det_uid_index is None:
            det_uid_index = det_feature.GetFieldIndex("idu")
        det_uid = det_feature.GetFieldAsString(det_uid_index)
        det_geom = det_feature.GetGeometryRef().Clone()
        # Check for existing links with this detection
        link_layer.SetAttributeFilter(f"detection_id = '{det_uid}'")
        for link_feature in link_layer:
            dec_fid = link_feature.GetField("declaration_id")
            dec_feature = dec_layer.GetFeature(dec_fid)
            if dec_feature is None:
                link_tuple = (dec_fid, det_uid)
                result["del"].add(link_tuple)
                if str(link_tuple) not in del_cause_dict:
                    del_cause_dict[str(link_tuple)] = set()
                cause = f"Dossier {dec_fid} not found"
                del_cause_dict[str(link_tuple)].add(cause)
            else:
                creation_iso = dec_feature.GetField("creation").replace("/", "-")
                linked_dec_dict[dec_fid] = {
                    "creation": datetime.fromisoformat(creation_iso),
                }
            old_linked_dec_set.add(dec_fid)
        if det_geom is None:
            _user_logger.error(f"Null geometry for detection '{det_uid}'.")
        elif det_geom.IsEmpty():
            _user_logger.error(f"Empty geometry for detection '{det_uid}'.")
        elif det_geom.IsValid():
            # Pair this detection with intersecting declarations
            for dec_feature in dec_layer:
                dec_geom = dec_feature.GetGeometryRef().Clone()
                dec_fid = dec_feature.GetFID()
                if dec_geom is None:
                    _user_logger.error(f"Null geometry for declaration '{dec_fid}'.")
                elif dec_geom.IsEmpty():
                    _user_logger.error(f"Empty geometry for declaration '{dec_fid}'.")
                elif dec_geom.IsValid():
                    if need_swap:
                        dec_geom.SwapXY()
                    if transform is not None:
                        dec_geom.Transform(transform)
                    if det_geom.Intersects(dec_geom):
                        creation_iso = dec_feature.GetField("creation").replace("/", "-")
                        linked_dec_dict[dec_fid] = {
                            "creation": datetime.fromisoformat(creation_iso),
                        }
                else:
                    _user_logger.error(f"Invalid geometry for declaration '{dec_fid}'.")
        else:
            _user_logger.error(f"Invalid geometry for detection '{det_uid}'.")
        # Check for duplicates, and find which one will be kept
        latest_fid = None
        for dec_fid in list(linked_dec_dict):
            dec_feature = dec_layer.GetFeature(dec_fid)
            creation_iso = dec_feature.GetField("creation").replace("/", "-")
            creation_dt = datetime.fromisoformat(creation_iso)
            if linked_dec_dict[dec_fid] is None:
                linked_dec_dict[dec_fid] = {
                    "creation": creation_dt,
                }
            if latest_fid is None or linked_dec_dict[latest_fid]["creation"] < creation_dt:
                latest_fid = dec_fid
        # Decide if found link will be created, deleted, or ignored
        for dec_fid in list(linked_dec_dict):
            # (declaration_fid, detection_fid) tuple
            link_tuple = (dec_fid, det_uid)
            if dec_fid != latest_fid and dec_fid in old_linked_dec_set:
                # Duplicate existing link: mark for deletion
                result["del"].add(link_tuple)
                if str(link_tuple) not in del_cause_dict:
                    del_cause_dict[str(link_tuple)] = set()
                cause = f"Duplicate link for detection {det_uid}"
                del_cause_dict[str(link_tuple)].add(cause)
            elif dec_fid == latest_fid and dec_fid not in old_linked_dec_set:
                # New link: mark for creation
                result["new"].add(link_tuple)
            elif dec_fid != latest_fid and dec_fid not in old_linked_dec_set:
                # Duplicate new link: ignored
                ignored_new_links_count += 1
            elif dec_fid == latest_fid and dec_fid in old_linked_dec_set:
                # Still valid existing link: ignored
                ignored_old_links_count += 1
        link_layer.SetAttributeFilter(None)
    del_list = list(result["del"])
    _user_logger.warning(f"Links deletion list: {del_list} (Count: {len(del_list)})")
    _user_logger.debug(f"Count of new links to add: {len(result['new'])}")
    _user_logger.debug(f"Count of ignored new links: {ignored_new_links_count}")
    _user_logger.debug(f"Count of kept old links: {ignored_old_links_count}")
    for link_tuple in del_list:
        message = (
            f"Link between declaration {link_tuple[0]} "
            + f"and detection {link_tuple[1]} will be deleted "
            + f"(Cause·s: {del_cause_dict[str(link_tuple)]})"
        )
        _user_logger.warning(message)
    return result


# -- MAIN FUNCTION --


def main() -> int:
    """Main routine, entrypoint for the program

    No argument. Those are extracted from the CLI.
    See cli_arg_parser().

    Returns:
        Shell exit code of the execution
    """
    try:
        _user_logger.info("Start of declarations' pairing with detections.")
        cli_args = cli_arg_parser()
        # Configure logging
        if cli_args.admin_prefix is not None:
            _admin_logger.set_prefix(cli_args.admin_prefix)
        if cli_args.user_prefix is not None:
            _user_logger.set_prefix(cli_args.user_prefix)
        if cli_args.logging_level:
            _base_logger.setLevel(cli_args.logging_level)
        elif cli_args.verbose:
            _base_logger.setLevel(logging.DEBUG)
        else:
            _base_logger.setLevel(logging.INFO)
        # Read configuration
        _user_logger.info("Loading configuration...")
        configuration = load_configuration(cli_args.path)
        # OGR layers and spatial references
        _user_logger.info("Preparing OGR entities...")
        latlon_sr_name_list = ["WGS 84"]
        ogr_pg_connection = ogr.Open("PG: " + configuration["main_database"]["_pg_string"])
        ## Declarations layer
        declaration_table = ".".join(
            (
                configuration["main_database"]["schema"],
                configuration["main_database"]["tables"]["declarations"],
            )
        )
        declaration_ogr_layer = ogr_pg_connection.GetLayerByName(declaration_table)
        if declaration_ogr_layer is None:
            raise Exception(f"Declaration layer '{declaration_table}' was not loaded.")
        _user_logger.debug(
            f"FID column for declaration layer: '{declaration_ogr_layer.GetFIDColumn()}'"
        )
        declaration_osr_sr = declaration_ogr_layer.GetSpatialRef()
        if declaration_osr_sr is None:
            raise Exception(
                f"Spatial reference for declaration layer '{declaration_table}' was not found."
            )
        is_declaration_sr_latlon = (
            declaration_osr_sr.EPSGTreatsAsLatLong()
            or declaration_osr_sr.GetName() in latlon_sr_name_list
        )
        _user_logger.debug(f"Declarations layer's SRS: {declaration_osr_sr.GetName()}")
        ## Detections layer
        detection_table = ".".join(
            (
                configuration["main_database"]["schema"],
                configuration["main_database"]["tables"]["detections"],
            )
        )
        detection_ogr_layer = ogr_pg_connection.GetLayerByName(detection_table)
        if detection_ogr_layer is None:
            raise Exception(f"Detection layer '{detection_table}' was not loaded.")
        _user_logger.debug(
            f"FID column for detection layer: '{detection_ogr_layer.GetFIDColumn()}'"
        )
        detection_osr_sr = detection_ogr_layer.GetSpatialRef()
        if detection_osr_sr is None:
            raise Exception(
                f"Spatial reference for detection layer '{detection_table}' was not found."
            )
        is_detection_sr_latlon = (
            detection_osr_sr.EPSGTreatsAsLatLong()
            or detection_osr_sr.GetName() in latlon_sr_name_list
        )
        _user_logger.debug(f"Detections layer's SRS: {detection_osr_sr.GetName()}")
        ## Pairing layer
        pairing_table = ".".join(
            (
                configuration["main_database"]["schema"],
                configuration["main_database"]["tables"]["links"],
            )
        )
        pairing_ogr_layer = ogr_pg_connection.GetLayerByName(pairing_table)
        if pairing_ogr_layer is None:
            raise Exception(f"Pairing layer '{pairing_table}' was not loaded.")
        ## Coordinates transformations
        coordinates_transformation = None
        need_coordinates_swap = (
            False  # True if the two spatial references use a different axis order
        )
        if detection_osr_sr != declaration_osr_sr:
            _user_logger.debug("Coordinates transformation is necessary.")
            coordinates_transformation = osr.CoordinateTransformation(
                declaration_osr_sr, detection_osr_sr
            )
            need_coordinates_swap = (is_detection_sr_latlon and not is_declaration_sr_latlon) or (
                is_declaration_sr_latlon and not is_detection_sr_latlon
            )
            if need_coordinates_swap:
                _user_logger.debug("Axis order swapping is necessary for this transformation.")
        # Check for duplicates in declarations
        _user_logger.info("Checking for conflicting declarations...")
        dupe_dec_set = check_declared_parcels(declaration_ogr_layer)
        _user_logger.info("Deleting conflicting declarations from database...")
        delete_before_matching(configuration["main_database"], dupe_dec_set)
        # Pairing
        _user_logger.info("Matching pairs...")
        match_dict = match_dec_to_det(
            declaration_ogr_layer,
            detection_ogr_layer,
            pairing_ogr_layer,
            coordinates_transformation,
            need_coordinates_swap,
        )
        _user_logger.info("Writing new pairs in database...")
        insert_new(configuration["main_database"], match_dict["new"])
        _user_logger.info("Deleting conflicting pairs from database...")
        delete_after_matching(configuration["main_database"], match_dict["del"])
        _user_logger.info("End of declarations' pairing with detections.")
        return 0
    except Exception:
        _admin_logger.error(traceback.format_exc())
        _user_logger.error("Failed pairing declarations to detections.")
        return 1


# -- MAIN SCRIPT --


if __name__ == "__main__":
    exit_code = main()
    sys.exit(exit_code)
