from travian.automations import adventure, build, dead_farm, farm_list, report_collector, tasks, oasis_clear, farm_trim

AUTOMATIONS = {
    report_collector.name: report_collector,
    oasis_clear.name: oasis_clear,
    farm_trim.name: farm_trim,
    farm_list.name: farm_list,
    build.name: build,
    adventure.name: adventure,
    tasks.name: tasks,
    dead_farm.name: dead_farm,
}
