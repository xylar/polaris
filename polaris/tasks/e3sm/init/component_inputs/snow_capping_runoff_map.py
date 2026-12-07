import os

import numpy as np
import xarray as xr
from mpas_tools.logging import check_call

from polaris import Step
from polaris.tasks.e3sm.init.component_inputs.snow_capping_runoff import (
    build_snow_capping_map,
    conservation_error,
    glaciated_area,
    lon_lat_to_xyz,
    map_dataset,
    ocean_graph_from_mpas,
    outlets_from_network,
    route_to_outlets,
)
from polaris.viz.spherical import plot_global_mpas_field

#: The raw 3-arcminute glacier dataset that ELM's ``PCT_GLACIER`` comes from
GLACIER_FILENAME = 'mksrf_glacier_3x3min_simyr2000.c120926.nc'

#: The map this step writes
MAP_FILENAME = 'snow_capping_runoff_map.nc'

#: The concentration diagnostic this step writes
CONCENTRATION_FILENAME = 'snow_capping_runoff_concentration.nc'

#: The MOSART parameter file, when ``mosart_parameter_file`` names one
MOSART_FILENAME = 'mosart_parameters.nc'

#: How many of the largest concentrations are logged
N_HOT_SPOTS = 20

#: The ocean-mesh fields the map is built from
_MESH_VARIABLES = [
    'xCell',
    'yCell',
    'zCell',
    'latCell',
    'lonCell',
    'areaCell',
    'cellsOnCell',
    'nEdgesOnCell',
    'cellsOnEdge',
    'dcEdge',
]


class SnowCappingRunoffMapStep(Step):
    """
    A step for the map that carries snow-capping runoff from the runoff grid
    to the ocean, spread only as far as the concentration limit in
    ``[snow_capping_runoff_map]`` requires.

    On unified meshes the runoff grid is the culled land mesh.  The map
    replaces the one E3SM names in ``ROF2OCN_ICE_RMAPNAME``; river runoff
    keeps its own map.

    The reference runoff is routed to outlets as MOSART routes ice runoff:
    along MOSART's ``dnID`` when ``mosart_parameter_file`` names the mesh's
    MOSART parameter file.  Otherwise, each land cell south of
    ``unrouted_latitude`` is its own outlet and the rest drain down the
    surface elevation the topography workflow remapped to the base mesh.

    Attributes
    ----------
    cull_mesh_step : polaris.tasks.e3sm.init.topo.cull.CullMeshStep
        The step that wrote the culled meshes and their SCRIP files

    topo_step : polaris.Step
        The step that remapped topography to the base mesh
    """

    def __init__(
        self,
        component,
        subdir,
        cull_mesh_step,
        topo_step,
        name='snow_capping_runoff_map',
    ):
        """
        Create a new step.

        Parameters
        ----------
        component : polaris.Component
            The component the step belongs to.

        subdir : str
            The subdirectory for the step.

        cull_mesh_step : polaris.tasks.e3sm.init.topo.cull.CullMeshStep
            The step that wrote the culled meshes and their SCRIP files.

        topo_step : polaris.Step
            The step that remapped topography to the base mesh, with
            ``base_elevation`` in ``topography_remapped.nc``.

        name : str, optional
            The name of the step.
        """
        super().__init__(component=component, name=name, subdir=subdir)
        self.cull_mesh_step = cull_mesh_step
        self.topo_step = topo_step

        for filename in [
            'culled_ocean_mesh.nc',
            'culled_ocean_mesh.scrip.nc',
            'culled_land_mesh.nc',
            'culled_land_mesh.scrip.nc',
            'land_map_culled_to_base.nc',
        ]:
            self.add_input_file(
                filename=filename,
                work_dir_target=os.path.join(cull_mesh_step.path, filename),
            )
        self.add_input_file(
            filename='topography_remapped.nc',
            work_dir_target=os.path.join(
                topo_step.path, 'topography_remapped.nc'
            ),
        )
        self.add_input_file(
            filename=GLACIER_FILENAME,
            target=GLACIER_FILENAME,
            database='glacier',
        )
        self.add_output_file(filename=MAP_FILENAME)
        self.add_output_file(filename=CONCENTRATION_FILENAME)

    def setup(self):
        """
        Link the MOSART parameter file, if the config names one.
        """
        super().setup()
        mosart_file = self.config.get(
            'snow_capping_runoff_map', 'mosart_parameter_file'
        ).strip()
        if mosart_file:
            self.add_input_file(
                filename=MOSART_FILENAME,
                target=os.path.abspath(mosart_file),
            )

    def run(self):
        """
        Build the map and report the concentration it gives.
        """
        super().run()
        logger = self.logger
        section = self.config['snow_capping_runoff_map']
        max_concentration = section.getfloat('max_concentration')
        smoothing_steps = section.getint('smoothing_steps')
        min_radius_km = section.getfloat('min_footprint_radius_km')
        cut_latitude = section.getfloat('iceberg_removal_latitude')
        unrouted_latitude = section.getfloat('unrouted_latitude')

        with xr.open_dataset('culled_ocean_mesh.nc') as ds:
            ds_mesh = ds[_MESH_VARIABLES].load()
            sphere_radius = _sphere_radius(ds_mesh)
        ocean = ocean_graph_from_mpas(ds_mesh, cut_latitude=cut_latitude)
        logger.info(
            f'Ocean mesh: {ocean.n_cells} cells, {ocean.coastal.sum()} coastal'
        )

        with xr.open_dataset('culled_land_mesh.scrip.nc') as ds:
            ds_land = ds.load()
        land_lon = ds_land.grid_center_lon.values
        land_lat = ds_land.grid_center_lat.values
        land_area = ds_land.grid_area.values

        logger.info('Remapping glacier fraction to the runoff grid')
        with xr.open_dataset(GLACIER_FILENAME) as ds:
            glaciated = glaciated_area(
                land_lon=land_lon,
                land_lat=land_lat,
                glacier_lon=ds.LON.values,
                glacier_lat=ds.LAT.values,
                pct_glacier=ds.PCT_GLACIER.values,
                landmask=ds.LANDMASK.values,
            )
        logger.info(
            f'  glaciated area: '
            f'{glaciated.sum() * (sphere_radius * 1e-3) ** 2:.4g} km^2'
        )

        land_xyz = lon_lat_to_xyz(land_lon, land_lat)
        if os.path.exists(MOSART_FILENAME):
            logger.info('Routing the reference runoff along MOSART dnID')
            outlet = _route_along_mosart(land_xyz)
            routing = 'MOSART dnID'
        else:
            logger.info('Routing the reference runoff to coastal outlets')
            outlet = _route(unrouted_latitude)
            routing = (
                f'priority-flood on surface elevation, unrouted south of '
                f'{unrouted_latitude}'
            )
        logger.info(
            f'  {np.unique(outlet).size} outlets for {outlet.size} land cells'
        )

        logger.info('Spreading snow-capping runoff')
        result = build_snow_capping_map(
            land_xyz=land_xyz,
            land_area=land_area,
            land_reference=glaciated,
            ocean=ocean,
            limit=max_concentration,
            land_outlet=outlet,
            smoothing_steps=smoothing_steps,
            min_radius=min_radius_km * 1e3 / sphere_radius,
            logger=logger,
        )
        error = conservation_error(result.matrix, land_area, ocean.area)
        logger.info(
            f'  {result.matrix.nnz} map entries, largest relative '
            f'conservation error {error:.3g}'
        )

        with xr.open_dataset('culled_ocean_mesh.scrip.nc') as ds:
            ds_ocean_scrip = ds.load()
        # the map conserves with the areas it was built with
        ds_ocean_scrip['grid_area'] = ('grid_size', ocean.area)
        ds_map = map_dataset(
            result.matrix,
            ds_land_scrip=ds_land,
            ds_ocean_scrip=ds_ocean_scrip,
            attrs={
                'title': 'Snow-capping runoff map',
                'max_concentration': max_concentration,
                'smoothing_steps': smoothing_steps,
                'min_footprint_radius_km': min_radius_km,
                'iceberg_removal_latitude': cut_latitude,
                'reference_runoff': 'uniform over glaciated land',
                'routing': routing,
                'glacier_dataset': GLACIER_FILENAME,
                'conservation_error': error,
            },
        )
        _write_cdf5(ds_map, MAP_FILENAME, logger)

        ds_conc = _concentration_dataset(
            result, ds_mesh, max_concentration, error
        )
        ds_conc.to_netcdf(CONCENTRATION_FILENAME)
        _log_hot_spots(ds_conc, logger)
        self._plot(ds_conc)

    def _plot(self, ds_conc):
        """
        Plot the concentration factor around each pole.
        """
        with xr.open_dataset('culled_ocean_mesh.nc') as ds_mesh:
            ds_mesh = ds_mesh.load()
        lat = np.rad2deg(ds_mesh.latCell.values)
        for hemisphere, projection, extent, cells in (
            ('south', 'SouthPolarStereo', (-180, 180, -90, -55), lat < -50),
            ('north', 'NorthPolarStereo', (-180, 180, 55, 90), lat > 50),
        ):
            cell_indices = np.nonzero(cells)[0]
            plot_global_mpas_field(
                da=ds_conc.concentrationFactor.isel(nCells=cell_indices),
                out_filename=f'concentration_{hemisphere}.png',
                config=self.config,
                colormap_section='snow_capping_runoff_concentration_viz',
                mesh_ds=ds_mesh,
                title='Snow-capping runoff concentration factor',
                colorbar_label='concentration factor',
                projection_name=projection,
                cell_indices=cell_indices,
                extent=extent,
                circular_boundary=True,
            )


def _route_along_mosart(land_xyz):
    """
    Route each culled land cell to its outlet along MOSART's ``dnID``.
    """
    with xr.open_dataset(MOSART_FILENAME) as ds:
        lon = np.deg2rad(ds.lon.values)
        lat = np.deg2rad(ds.lat.values)
        network_id = ds.ID.values
        downstream_id = ds.dnID.values
    return outlets_from_network(
        land_xyz=land_xyz,
        network_xyz=lon_lat_to_xyz(lon, lat),
        network_id=network_id,
        downstream_id=downstream_id,
    )


def _route(unrouted_latitude):
    """
    Route each culled land cell to a coastal outlet along the surface
    elevation remapped to the base mesh.
    """
    with xr.open_dataset('culled_land_mesh.nc') as ds:
        n_cells = ds.sizes['nCells']
        cells_on_cell = ds.cellsOnCell.values.astype(np.int64) - 1
        n_edges_on_cell = ds.nEdgesOnCell.values
        lat = np.rad2deg(ds.latCell.values)
    cells_on_cell[(cells_on_cell < 0) | (cells_on_cell >= n_cells)] = -1
    with xr.open_dataset('land_map_culled_to_base.nc') as ds:
        to_base = ds.mapCulledToBaseCell.values
    with xr.open_dataset('topography_remapped.nc') as ds:
        elevation = ds.base_elevation.values[to_base]
    return route_to_outlets(
        cells_on_cell=cells_on_cell,
        n_edges_on_cell=n_edges_on_cell,
        elevation=elevation,
        unrouted=lat < unrouted_latitude,
    )


def _sphere_radius(ds_mesh):
    """
    The radius of the sphere the mesh is on, in meters.
    """
    if 'sphere_radius' in ds_mesh.attrs:
        return float(ds_mesh.attrs['sphere_radius'])
    xyz = np.stack(
        [ds_mesh[name].values for name in ('xCell', 'yCell', 'zCell')], axis=1
    )
    return float(np.median(np.sqrt((xyz**2).sum(axis=1))))


def _concentration_dataset(result, ds_mesh, max_concentration, error):
    """
    The concentration diagnostic on the ocean mesh.
    """
    ds = xr.Dataset()
    ds['concentrationFactor'] = ('nCells', result.concentration)
    ds.concentrationFactor.attrs['long_name'] = (
        'glaciated land area whose snow-capping runoff enters each ocean '
        'cell, per unit of the cell area'
    )
    ds['catchmentFactor'] = (
        'nCells',
        result.catchment
        / (ds_mesh.areaCell.values / _sphere_radius(ds_mesh) ** 2),
    )
    ds.catchmentFactor.attrs['long_name'] = (
        'concentration factor before spreading: the glaciated area nearest '
        'each coastal cell, per unit of the cell area'
    )
    ds['latCell'] = ds_mesh.latCell
    ds['lonCell'] = ds_mesh.lonCell
    ds.attrs['max_concentration'] = max_concentration
    ds.attrs['conservation_error'] = error
    return ds


def _log_hot_spots(ds_conc, logger):
    """
    Log the largest concentration factors and where they are.
    """
    conc = ds_conc.concentrationFactor.values
    lat = np.rad2deg(ds_conc.latCell.values)
    lon = np.rad2deg(ds_conc.lonCell.values)
    before = ds_conc.catchmentFactor.values
    logger.info(
        f'Largest concentration factors (limit '
        f'{ds_conc.attrs["max_concentration"]}):'
    )
    logger.info('   cell      lat      lon   factor   before')
    for i in np.argsort(-conc)[:N_HOT_SPOTS]:
        logger.info(
            f'  {i + 1:6d} {lat[i]:8.3f} {lon[i]:8.3f} {conc[i]:8.2f} '
            f'{before[i]:8.2f}'
        )


def _write_cdf5(ds, filename, logger):
    """
    Write a NETCDF3_64BIT_DATA file, by way of NETCDF4, which is far faster
    to write.
    """
    netcdf4 = filename.replace('.nc', '.netcdf4.nc')
    ds.to_netcdf(netcdf4, format='NETCDF4')
    check_call(['ncks', '-O', '-5', netcdf4, filename], logger)
    os.remove(netcdf4)
