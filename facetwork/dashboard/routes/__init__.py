# Copyright 2025 Ralph Lemke
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Route registration for the Facetwork Dashboard."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastapi import FastAPI


def register_routes(app: FastAPI) -> None:
    """Include all route modules."""
    from .core.api import router as api_router
    from .core.health import router as health_router
    from .core.home import router as home_router
    from .domain.census_maps import router as census_maps_router
    from .domain.climate_trends import router as climate_trends_router
    from .domain.nfl import router as nfl_router
    from .domain.site_selection import router as site_selection_router
    from .domain.stocks import router as stocks_router
    from .execution.catalog import router as catalog_router
    from .execution.runners import router as runners_router
    from .execution.steps import router as steps_router
    from .execution.tasks import router as tasks_router
    from .monitoring.handlers import router as handlers_router
    from .monitoring.namespaces import router as namespaces_router
    from .monitoring.output import router as output_router
    from .monitoring.servers import router as servers_router
    from .monitoring.sources import router as sources_router
    from .v3.admin import router as v3_admin_router
    from .v3.approvals import router as v3_approvals_router
    from .v3.data import router as v3_data_router
    from .v3.filters import router as v3_filters_router
    from .v3.fleet import router as v3_fleet_router
    from .v3.handlers import router as v3_handlers_router
    from .v3.infra import router as v3_infra_router
    from .v3.library import router as v3_library_router
    from .v3.login import router as v3_login_router
    from .v3.servers import router as v3_servers_router
    from .v3.steps import router as v3_steps_router
    from .v3.tasks import router as v3_tasks_router
    from .v3.workflow_detail import router as v3_workflow_router

    app.include_router(health_router)
    app.include_router(home_router)
    app.include_router(runners_router)
    app.include_router(steps_router)
    app.include_router(servers_router)
    app.include_router(handlers_router)
    app.include_router(tasks_router)
    app.include_router(sources_router)
    app.include_router(namespaces_router)
    app.include_router(api_router)
    app.include_router(catalog_router)
    app.include_router(v3_workflow_router)
    app.include_router(v3_approvals_router)
    app.include_router(v3_fleet_router)
    app.include_router(v3_servers_router)
    app.include_router(v3_handlers_router)
    app.include_router(v3_infra_router)
    app.include_router(v3_library_router)
    app.include_router(v3_steps_router)
    app.include_router(v3_tasks_router)
    app.include_router(v3_data_router)
    app.include_router(v3_admin_router)
    app.include_router(v3_login_router)
    app.include_router(v3_filters_router)
    app.include_router(output_router)
    app.include_router(census_maps_router)
    app.include_router(site_selection_router)
    app.include_router(climate_trends_router)
    app.include_router(stocks_router)
    app.include_router(nfl_router)
