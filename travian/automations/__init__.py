from travian.automations import adventure, build, dead_farm, farm_list, report_collector, tasks

AUTOMATIONS = {
    report_collector.name: report_collector,
    farm_list.name: farm_list,
    build.name: build,
    adventure.name: adventure,
    tasks.name: tasks,
    dead_farm.name: dead_farm,
}
