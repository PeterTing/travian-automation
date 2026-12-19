from travian.functions import adventure, buildings, celebration, dead_farm, farm_list, tasks, training, village_summary

FUNCTIONS = {
    village_summary.name: village_summary,
    buildings.name: buildings,
    farm_list.name: farm_list,
    adventure.name: adventure,
    training.name: training,
    celebration.name: celebration,
    tasks.name: tasks,
    dead_farm.name: dead_farm,
}
