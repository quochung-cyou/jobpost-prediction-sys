import confusion
import cost
import flow
import gap
import monthly
import quality
import quota

for module in (gap, flow, quota, cost, monthly, quality, confusion):
    print(module.render())
