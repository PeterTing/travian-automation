from travian.functions import report_collector, adventure, buildings, celebration, dead_farm, farm_list, tasks, training, village_summary, oasis_clear, farm_trim

FUNCTIONS = {
    village_summary.name: village_summary,
    buildings.name: buildings,
    farm_list.name: farm_list,
    adventure.name: adventure,
    training.name: training,
    celebration.name: celebration,
    tasks.name: tasks,
    dead_farm.name: dead_farm,
    report_collector.name: report_collector,
    oasis_clear.name: oasis_clear,
    farm_trim.name: farm_trim,
}
