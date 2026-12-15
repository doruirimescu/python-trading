import math
import random
import matplotlib.pyplot as plt

N_POINTS = 200
t = [i/N_POINTS for i in range(N_POINTS)]
w = 5
a = 1
y = []
for i in t:
    # add noise
    w_ = w + random.random()*2
    y.append(a*(math.sin(2*math.pi*i*w_) + a ))

mean = sum(y) / len(y)
std = math.sqrt(sum([(y_i - mean)**2 for y_i in y]) / len(y))
plt.plot(t, y)
plt.plot(t, [mean for _ in t], label='Mean', color='black')
plt.plot(t, [mean + std for _ in t], label='Mean + std', color='red')
plt.plot(t, [mean - std for _ in t], label='Mean - std', color='green')
plt.xlabel('Time')
plt.ylabel('Amplitude')
plt.legend(('Signal', 'Mean', 'Mean + std', 'Mean - std'))
plt.grid()
plt.show()


# import math
# import matplotlib.pyplot as plt

# N_POINTS = 500
# t = [i/N_POINTS for i in range(N_POINTS)]
# w = 5
# a = 1
# y = [a*math.sin(2*math.pi*i*w) + a for i in t]

# plt.plot(t, y)
# plt.xlabel('Time')
# plt.ylabel('Amplitude')
# plt.grid()
# plt.show()
