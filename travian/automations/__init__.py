from travian.automations import adventure, build, dead_farm, farm_list, tasks

AUTOMATIONS = {
    farm_list.name: farm_list,
    build.name: build,
    adventure.name: adventure,
    tasks.name: tasks,
    dead_farm.name: dead_farm,
}
